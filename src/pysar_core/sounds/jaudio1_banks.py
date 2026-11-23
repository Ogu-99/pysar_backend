"""Resolve JAudio1 instruments and their numbered wave systems.

bank_of() applies JAudio1 playback rules to version-0 IBNK records. NumberedWaves resolves each WSYS identifier. Shared
AW parsing and region spans come from jaudio2_banks.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from pysar_core.binary import Buffer
from pysar_core.codec import afc
from pysar_core.codec.audio import Audio
from pysar_core.errors import FormatError, RenderError
from pysar_core.formats.jaudio import aw, ibnk, ibnk0, wsys
from pysar_core.sequence.commands import FULL_VOLUME, PAN_CENTER
from pysar_core.sounds.banks import ALL_VALUES, Bank, Instrument, KeyRegion, Program, ProgramKind, VelocityRegion
from pysar_core.sounds.jaudio2_banks import NO_WAVE, WaveSystemWaves, envelope_of, region_spans, wave_summary
from pysar_core.sounds.jaudio_programs import number_kind
from pysar_core.sounds.oscillators import Effect, Oscillator, Oscillators, RandomEffect, SenseEffect, Table
from pysar_core.sounds.waves import WaveSummary

PROGRAMS = ibnk0.PROGRAM_COUNT
DRUM_PAN_RANGE = 127
PERC_RELEASE = 1000
DRUM_OSCILLATOR = Oscillator(target=0, rate=1.0, attack=None, release=None)
MIDDLE = 0.5
OWN_WAVE_SYSTEM = 0xFFFF


@dataclass(frozen=True, slots=True)
class SystemGroup:
    """A wave group and its .aw data. stored_path is the path the archive stores for the .aw file."""

    system: wsys.Wsys
    group: int
    data: Buffer | None
    stored_path: str | None = None


@dataclass(frozen=True, slots=True)
class WaveSystemsData:
    groups: Sequence[SystemGroup | None]


class NumberedWaves(WaveSystemWaves):
    def __init__(self, data: WaveSystemsData) -> None:
        groups = data.groups
        first = next((group.system for group in groups if group is not None), wsys.Wsys())
        super().__init__(first, [None if group is None else group.data for group in groups])
        self._records: dict[int, wsys.Wave] = {}
        self._names: dict[int, str] = {}
        self._wave_stored_paths: dict[int, str | None] = {}
        self._places = {}
        self._numbers: dict[tuple[int, int], int] = {}
        self._addresses: dict[int, tuple[int, int]] | None = None
        base = 0
        for system in _systems_of(groups):
            ids = system.wave_ids()
            for wave_id, (group, index) in ids.items():
                found = _place_of(groups, system, group)
                if found is not None:
                    place, system_group = found
                    number = base + wave_id
                    self._numbers.setdefault((system.wsys_id, wave_id), number)
                    self._places[number] = place, index
                    self._records[number] = system.groups[group].waves[index]
                    self._names[number] = system.groups[group].name
                    self._wave_stored_paths[number] = system_group.stored_path

            base += max(ids, default=-1) + 1

        self._count = base

    def number(self, wsys_id: int, wave_id: int) -> int | None:
        return self._numbers.get((wsys_id, wave_id))

    def address(self, number: int) -> tuple[int, int] | None:
        """Return the wave system ID and wave ID of a wave number, None if no system has it."""
        if self._addresses is None:
            self._addresses = {value: key for key, value in self._numbers.items()}

        return self._addresses.get(number)

    def record(self, index: int) -> wsys.Wave:
        record = self._records.get(index)
        if record is None:
            raise RenderError(f"bank wave systems have no wave at index {index!r}")

        return record

    def summary(self, index: int) -> WaveSummary:
        if index not in self._records:
            return NO_WAVE

        return wave_summary(self._records[index])

    def _decode(self, index: int) -> Audio:
        record = self.record(index)
        place, _ = self._places[index]
        data = self._groups[place]
        if data is None:
            name = self._names[index]
            stored = self._wave_stored_paths.get(index) or name
            raise RenderError(f"wave {index!r} refers to missing archive {name!r}", stored_path=stored)

        try:
            audio = afc.decode_wave(record, aw.wave_data(data, record))
            audio.check()
            return audio
        except (FormatError, ValueError) as error:
            raise RenderError(f"cannot decode wave {index!r}") from error


def _systems_of(groups: Sequence[SystemGroup | None]) -> list[wsys.Wsys]:
    systems: list[wsys.Wsys] = []
    for group in groups:
        if group is not None and not any(system is group.system for system in systems):
            systems.append(group.system)

    return systems


def _place_of(groups: Sequence[SystemGroup | None], system: wsys.Wsys, group: int) -> tuple[int, SystemGroup] | None:
    """Return the place of a wave group in groups and the entry found there."""
    for place, each in enumerate(groups):
        if each is not None and each.system is system and each.group == group:
            return place, each

    return None


def bank_of(bank: ibnk0.Ibnk0, waves: NumberedWaves) -> Bank:
    reading = _Reading(waves)
    programs: list[Program | None] = []
    kinds: list[ProgramKind | None] = []
    for program in bank.programs[:PROGRAMS]:
        regions: Program | None = None
        kind: ProgramKind | None = None
        if isinstance(program, ibnk0.Instrument):
            regions, kind = reading.instrument(program), instrument_kind(program)
        elif isinstance(program, ibnk0.DrumSet):
            regions, kind = reading.drum_set(program), ProgramKind.DRUM_SET

        programs.append(regions or None)
        kinds.append(kind)

    return Bank(programs, waves, kinds)


def instrument_kind(instrument: ibnk0.Instrument) -> ProgramKind:
    regions = instrument.key_regions
    if len(regions) > 1:
        return ProgramKind.KEY_SPLIT

    if regions and len(regions[0].velocities) > 1:
        return ProgramKind.VELOCITY_SPLIT

    return ProgramKind.SINGLE


def program_kind(bank: ibnk0.Ibnk0, number: int) -> ProgramKind | None:
    """Return the kind of a program. The number tells it for programs that play nothing."""
    return number_kind(bank, number)


class _Reading:
    def __init__(self, waves: NumberedWaves) -> None:
        self.waves = waves
        # Preserve shared oscillator identity when several instruments use the same table.
        self._tables: dict[int, Table] = {}
        self._oscillators: dict[int, Oscillator] = {}

    def instrument(self, instrument: ibnk0.Instrument) -> Program:
        slots = tuple(self.oscillator(each) for each in instrument.oscillators if each is not None)
        effects = _effects(instrument.rands, instrument.senses)
        key_regions = []
        for keys, region in region_spans((each.key, each) for each in instrument.key_regions):
            played = self.velocities(region.velocities, slots, effects, instrument)
            if played:
                key_regions.append(KeyRegion(keys, played))

        return tuple(key_regions)

    def velocities(
        self,
        regions: Sequence[ibnk.VelocityRegion],
        slots: tuple[Oscillator, ...],
        effects: tuple[Effect, ...],
        instrument: ibnk0.Instrument,
    ) -> tuple[VelocityRegion, ...]:
        played = []
        for velocities, region in region_spans((each.velocity, each) for each in regions):
            number = self._number(region)
            if number is None:
                continue

            base_key = self.waves.record(number).base_key
            volume = instrument.volume * region.volume
            shape = Oscillators(slots, volume, MIDDLE, effects=effects)
            pitch = instrument.pitch * region.pitch
            made = _instrument(number, base_key, pitch, shape)
            played.append(VelocityRegion(velocities, made))

        return tuple(played)

    def drum_set(self, drum_set: ibnk0.DrumSet) -> Program:
        key_regions = []
        for key, sound in enumerate(drum_set.keys[: len(ALL_VALUES)]):
            if sound is None:
                continue

            pan, release = PAN_CENTER, PERC_RELEASE
            if drum_set.pans is not None and drum_set.releases is not None:
                pan, release = drum_set.pans[key], drum_set.releases[key]

            played = self.drum(sound, key, pan, release)
            if played:
                key_regions.append(KeyRegion(range(key, key + 1), played))

        return tuple(key_regions)

    def drum(self, sound: ibnk0.PercussionKey, key: int, pan: int, release: int) -> tuple[VelocityRegion, ...]:
        effects = _effects(sound.rands, [])
        regions = ((each.velocity, each) for each in sound.velocities)
        played = []
        for velocities, region in region_spans(regions):
            number = self._number(region)
            if number is None:
                continue

            volume = sound.volume * region.volume
            shape = Oscillators((DRUM_OSCILLATOR,), volume, pan / DRUM_PAN_RANGE, release, effects)

            made = _instrument(number, key, sound.pitch * region.pitch, shape, pan)
            played.append(VelocityRegion(velocities, made))

        return tuple(played)

    def oscillator(self, oscillator: ibnk0.Oscillator) -> Oscillator:
        made = self._oscillators.get(id(oscillator))
        if made is None:
            attack, release = oscillator.attack, oscillator.release
            made = Oscillator(
                oscillator.target,
                oscillator.rate,
                self._table(attack),
                self._table(release),
                oscillator.width,
                oscillator.vertex,
                release_continues=attack is not None and attack is release,
            )
            self._oscillators[id(oscillator)] = made

        return made

    def _table(self, envelope: ibnk0.Envelope | None) -> Table | None:
        if envelope is None:
            return None

        table = self._tables.get(id(envelope))
        if table is None:
            points = envelope.points
            table = tuple((point.mode, point.time, point.value) for point in points)
            self._tables[id(envelope)] = table

        return table

    def _number(self, region: ibnk.VelocityRegion) -> int | None:
        if region.wsys_id == OWN_WAVE_SYSTEM:
            return None

        return self.waves.number(region.wsys_id, region.wave_id)


def _instrument(wave: int, original_key: int, pitch: float, shape: Oscillators, pan: int = PAN_CENTER) -> Instrument:
    attack, hold, decay, sustain, release = envelope_of(shape)
    return Instrument(
        wave,
        attack=attack,
        hold=hold,
        decay=decay,
        sustain=sustain,
        release=release,
        original_key=original_key,
        tune=pitch,
        volume=max(0, round(shape.volume * FULL_VOLUME)),
        pan=pan,
        oscillators=shape,
    )


def _effects(rands: Sequence[ibnk0.Rand | None], senses: Sequence[ibnk0.Sense | None]) -> tuple[Effect, ...]:
    effects: list[Effect] = []
    for slot in range(ibnk0.SLOTS):
        sense = senses[slot] if slot < len(senses) else None
        rand = rands[slot] if slot < len(rands) else None
        if sense is not None:
            effects.append(
                SenseEffect(sense.target, sense.sense_type, sense.max_point, sense.start_level, sense.end_level)
            )

        if rand is not None:
            effects.append(RandomEffect(rand.target, rand.base, rand.range))

    return tuple(effects)
