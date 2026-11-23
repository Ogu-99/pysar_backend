"""Resolve JAudio2 instruments and AW sample archives.

bank_of() translates IBNK records into shared instruments. Wave readers also serve JAudio1. Its instrument
interpretation lives separately in jaudio1_banks.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import TypeVar

from pysar_core.binary import Buffer
from pysar_core.codec import afc
from pysar_core.codec.audio import Audio
from pysar_core.errors import FormatError, RenderError
from pysar_core.formats.jaudio import aw, ibnk, ibnk0, wsys
from pysar_core.sequence.commands import FULL_VOLUME, PAN_CENTER
from pysar_core.sounds.banks import ALL_VALUES, Bank, Instrument, KeyRegion, Program, ProgramKind, VelocityRegion
from pysar_core.sounds.oscillators import (
    TARGET_VOLUME,
    Effect,
    Oscillator,
    Oscillators,
    RandomEffect,
    SenseEffect,
    Table,
    close_envelope,
)
from pysar_core.sounds.waves import DecodedCache, WaveSummary

PROGRAMS = 0xF0
DRUM_PAN_RANGE = 127
DRUM_OSCILLATOR = Oscillator(target=0, rate=1.0, attack=None, release=None)
MIDDLE = 0.5
DEFAULT_DRUM_RELEASE = 1000
NO_WAVE = WaveSummary(0, 0, 0)

GroupData = Sequence[Buffer | None]
Region = TypeVar("Region")


@dataclass(frozen=True, slots=True)
class WaveSystemData:
    """A wave system and the .aw data of its groups.

    Attributes:
        stored_paths: The paths the archive stores for the groups' .aw files, for errors about missing ones.
    """

    system: wsys.Wsys
    groups: GroupData
    stored_paths: Sequence[str | None] = ()


class WaveSystemWaves:
    def __init__(self, system: wsys.Wsys, groups: GroupData, stored_paths: Sequence[str | None] = ()) -> None:
        self.system = system
        self._groups = groups
        self._stored_paths = stored_paths
        self._places = system.wave_ids()
        self._count = max(self._places, default=-1) + 1
        self._decoded = DecodedCache()

    def __len__(self) -> int:
        return self._count

    def location(self, index: int) -> tuple[int, int] | None:
        return self._places.get(index)

    def record(self, index: int) -> wsys.Wave:
        place = self._places.get(index)
        if place is None:
            raise RenderError(f"wave system has no wave at index {index!r}")

        group, wave = place
        return self.system.groups[group].waves[wave]

    def summary(self, index: int) -> WaveSummary:
        if index not in self._places:
            return NO_WAVE

        return wave_summary(self.record(index))

    def audio(self, index: int) -> Audio:
        found = self._decoded.get(index)
        if found is None:
            found = self._decode(index)
            self._decoded[index] = found

        return found

    def _decode(self, index: int) -> Audio:
        record = self.record(index)
        group, _ = self._places[index]
        data = self._groups[group] if group < len(self._groups) else None
        if data is None:
            name = self.system.groups[group].name
            stored = self._stored_paths[group] if group < len(self._stored_paths) else None
            raise RenderError(f"wave {index!r} refers to missing archive {name!r}", stored_path=stored or name)

        try:
            audio = afc.decode_wave(record, aw.wave_data(data, record))
            audio.check()
            return audio
        except (FormatError, ValueError) as error:
            raise RenderError(f"cannot decode wave {index!r}") from error


def wave_summary(record: wsys.Wave) -> WaveSummary:
    rate = round(record.sample_rate)
    loop_start = record.loop_start if record.loops else None
    return WaveSummary(rate, played_samples(record), 1, loop_start=loop_start)


def played_samples(record: wsys.Wave) -> int:
    return record.loop_end if record.loops else record.sample_count


def bank_of(bank: ibnk.Ibnk | ibnk0.Ibnk0, waves: WaveSystemWaves) -> Bank:
    reading = _Reading(bank, waves)
    programs: list[Program | None] = []
    kinds: list[ProgramKind | None] = []
    for program in bank.programs[:PROGRAMS]:
        if isinstance(program, ibnk.Instrument | ibnk0.Instrument):
            regions = reading.instrument(program)
            kinds.append(instrument_kind(program))
        elif isinstance(program, ibnk.DrumSet | ibnk0.DrumSet):
            regions = reading.drum_set(program)
            kinds.append(ProgramKind.DRUM_SET)
        else:
            regions = None
            kinds.append(None)

        programs.append(regions or None)

    return Bank(programs, waves, kinds)


def instrument_kind(instrument: ibnk.Instrument | ibnk0.Instrument) -> ProgramKind:
    regions = instrument.key_regions
    if len(regions) > 1:
        return ProgramKind.KEY_SPLIT

    if regions and len(regions[0].velocities) > 1:
        return ProgramKind.VELOCITY_SPLIT

    return ProgramKind.SINGLE


class _Reading:
    def __init__(self, bank: ibnk.Ibnk | ibnk0.Ibnk0, waves: WaveSystemWaves) -> None:
        self.bank = bank
        self.waves = waves
        self._tables: dict[int, Table] = {}
        self._oscillators: dict[int, Oscillator] = {}

    def instrument(self, instrument: ibnk.Instrument | ibnk0.Instrument) -> Program:
        if isinstance(instrument, ibnk0.Instrument):
            slots = tuple(self.oscillator_0(each) for each in instrument.oscillators if each)
            found = [*instrument.rands, *instrument.senses]
            effects = tuple(_effect(effect) for effect in found if effect is not None)
        else:
            slots = tuple(self.oscillator(each) for each in instrument.oscillators)
            effects = tuple(_effect(effect) for effect in instrument.effects)

        key_regions = []
        for keys, region in region_spans((each.key, each) for each in instrument.key_regions):
            played = self.velocities(region.velocities, slots, effects, instrument)
            if played:
                key_regions.append(KeyRegion(keys, played))

        return tuple(key_regions)

    def drum_set(self, drum_set: ibnk.DrumSet | ibnk0.DrumSet) -> Program:
        key_regions = []
        for key, sound in enumerate(drum_set.keys[: len(ALL_VALUES)]):
            if sound is None:
                continue

            if isinstance(drum_set, ibnk0.DrumSet):
                assert isinstance(sound, ibnk0.PercussionKey)
                played = self.drum(_drum_0(drum_set, sound, key), key)
            else:
                assert isinstance(sound, ibnk.PercussionKey)
                played = self.drum(_drum_1(sound), key)

            if played:
                key_regions.append(KeyRegion(range(key, key + 1), played))

        return tuple(key_regions)

    def velocities(
        self,
        regions: Sequence[ibnk.VelocityRegion],
        slots: tuple[Oscillator, ...],
        effects: tuple[Effect, ...],
        instrument: ibnk.Instrument | ibnk0.Instrument,
    ) -> tuple[VelocityRegion, ...]:
        played = []
        for velocities, region in region_spans((each.velocity, each) for each in regions):
            record = self._record(region.wave_id)
            if record is None:
                continue

            volume = instrument.volume * region.volume
            shape = Oscillators(slots, volume, MIDDLE, effects=effects)
            made = _instrument(region, record.base_key, instrument.pitch, shape)
            played.append(VelocityRegion(velocities, made))

        return tuple(played)

    def drum(self, sound: "_Drum", key: int) -> tuple[VelocityRegion, ...]:
        effects = tuple(_effect(effect) for effect in sound.effects)
        regions = ((each.velocity, each) for each in sound.velocities)
        played = []
        for velocities, region in region_spans(regions):
            if self._record(region.wave_id) is None:
                continue

            volume = sound.volume * region.volume
            shape = Oscillators((DRUM_OSCILLATOR,), volume, sound.pan, sound.release, effects)
            # Drum samples keep their pitch when the triggering MIDI key changes.
            made = _instrument(region, key, sound.pitch, shape, sound.stored_pan)
            played.append(VelocityRegion(velocities, made))

        return tuple(played)

    def oscillator(self, oscillator: ibnk.Oscillator) -> Oscillator:
        made = self._oscillators.get(id(oscillator))
        if made is None:
            attack = oscillator.attack_envelope
            release = oscillator.release_envelope
            made = Oscillator(
                oscillator.target,
                oscillator.rate,
                self._table(attack),
                self._table(release),
                oscillator.scale,
                oscillator.vertex,
                release_continues=attack == release,
            )
            self._oscillators[id(oscillator)] = made

        return made

    def oscillator_0(self, oscillator: ibnk0.Oscillator) -> Oscillator:
        made = self._oscillators.get(id(oscillator))
        if made is None:
            attack, release = oscillator.attack, oscillator.release
            made = Oscillator(
                oscillator.target,
                oscillator.rate,
                self._points(attack),
                self._points(release),
                oscillator.width,
                oscillator.vertex,
                release_continues=attack is not None and attack is release,
            )
            self._oscillators[id(oscillator)] = made

        return made

    def _points(self, envelope: ibnk0.Envelope | None) -> Table | None:
        if envelope is None:
            return None

        table = self._tables.get(id(envelope))
        if table is None:
            table = tuple((point.mode, point.time, point.value) for point in envelope.points)
            self._tables[id(envelope)] = table

        return table

    def _table(self, offset: int) -> Table:
        bank = self.bank
        assert isinstance(bank, ibnk.Ibnk)
        table = self._tables.get(offset)
        if table is None:
            try:
                points = bank.envelope(offset)
            except ValueError as error:
                raise RenderError(f"cannot read oscillator table in bank {self.bank.bank_id!r}") from error

            table = tuple((point.mode, point.time, point.value) for point in points)
            self._tables[offset] = table

        return table

    def _record(self, wave_id: int) -> wsys.Wave | None:
        if self.waves.location(wave_id) is None:
            return None

        return self.waves.record(wave_id)


@dataclass(frozen=True, slots=True)
class _Drum:
    volume: float
    pitch: float
    pan: float
    stored_pan: int
    release: int
    effects: tuple[ibnk.Effect | ibnk0.Rand | ibnk0.Sense, ...]
    velocities: Sequence[ibnk.VelocityRegion]


def _drum_1(sound: ibnk.PercussionKey) -> _Drum:
    pan = sound.pan / DRUM_PAN_RANGE
    effects = tuple(sound.effects)
    return _Drum(sound.volume, sound.pitch, pan, sound.pan, sound.release, effects, sound.velocities)


def _drum_0(drum_set: ibnk0.DrumSet, sound: ibnk0.PercussionKey, key: int) -> _Drum:
    pan, stored_pan, release = MIDDLE, PAN_CENTER, DEFAULT_DRUM_RELEASE
    if drum_set.pans is not None and drum_set.releases is not None:
        stored_pan = drum_set.pans[key]
        pan = stored_pan / DRUM_PAN_RANGE
        release = drum_set.releases[key]

    effects = tuple(rand for rand in sound.rands if rand is not None)
    return _Drum(sound.volume, sound.pitch, pan, stored_pan, release, effects, sound.velocities)


def envelope_of(shape: Oscillators) -> tuple[int, int, int, int, int]:
    """Return the attack, hold, decay, sustain and release that a region with these oscillators reads as."""
    first = shape.slots[0] if shape.slots else None
    if first is None or first.target != TARGET_VOLUME:
        return (FULL_VOLUME,) * 5

    close = close_envelope(first, shape.direct_release)
    return close.attack, close.hold, close.decay, close.sustain, close.release


def envelope_is_table(shape: Oscillators | None) -> bool:
    """Tell whether a region's envelope is a table that envelope_of() only approximates."""
    if shape is None or not shape.slots or shape.slots[0].target != TARGET_VOLUME:
        return False

    return not close_envelope(shape.slots[0], shape.direct_release).exact


def _instrument(
    region: ibnk.VelocityRegion, original_key: int, pitch: float, shape: Oscillators, pan: int = PAN_CENTER
) -> Instrument:
    attack, hold, decay, sustain, release = envelope_of(shape)
    return Instrument(
        region.wave_id,
        attack=attack,
        hold=hold,
        decay=decay,
        sustain=sustain,
        release=release,
        original_key=original_key,
        tune=pitch * region.pitch,
        volume=max(0, round(shape.volume * FULL_VOLUME)),
        pan=pan,
        oscillators=shape,
    )


def _effect(effect: ibnk.Effect | ibnk0.Rand | ibnk0.Sense) -> Effect:
    if isinstance(effect, ibnk.Rand | ibnk0.Rand):
        return RandomEffect(effect.target, effect.base, effect.range)

    return SenseEffect(effect.target, effect.sense_type, effect.max_point, effect.start_level, effect.end_level)


def region_spans(regions: Iterable[tuple[int, Region]]) -> list[tuple[range, Region]]:
    spans = []
    low = 0
    for high, region in regions:
        top = min(high, ALL_VALUES[-1]) + 1
        if top > low:
            spans.append((range(low, top), region))
            low = top

    return spans
