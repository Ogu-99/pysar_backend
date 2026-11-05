"""Encode editable instruments as JAudio banks and wave systems.

written() produces an IBNK with a WSYS and one AFC-encoded AW file. It supports both JAudio generations and both IBNK
versions. read_back() decodes those files for playback checks. Conversion reports envelope and pan differences that
cannot fit the target bank layout.
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass, field, replace

from pysar_core.binary.structs import size_of
from pysar_core.codec import afc, pcm
from pysar_core.codec.audio import Audio, SampleArray
from pysar_core.errors import WriteError
from pysar_core.formats.jaudio import aw, ibnk, ibnk0, ibnks, wsys
from pysar_core.platform import Family
from pysar_core.sequence.commands import FULL_VOLUME, MIDDLE_C, PAN_CENTER
from pysar_core.sounds import envelope, jaudio1_banks, jaudio2_banks
from pysar_core.sounds.banks import ALL_VALUES, Bank, Instrument, Program
from pysar_core.sounds.jaudio2_banks import DRUM_OSCILLATOR
from pysar_core.sounds.oscillators import (
    LEVEL_ONE,
    MODE_HOLD,
    MODE_STOP,
    TARGET_PAN,
    TARGET_VOLUME,
    TICKS_PER_SECOND,
    Effect,
    Oscillator,
    RandomEffect,
    SenseEffect,
    Table,
)

BASE_KEY = MIDDLE_C
# Uncovered key and velocity ranges use an ID absent from every wave system.
NO_WAVE = 0xFFFF
# Preserve the unused final WSYS word observed in each engine generation.
RECORD_WORDS = {Family.JAUDIO2: 0x18, Family.JAUDIO1: 0x000E000E}
CURVE_SQUARE = 2
CURVE_EXPONENTIAL = 3
CURVE_LINEAR = 0
MAX_TICKS = 0x7FFF
MAX_LEVEL = 0x7FFF
IBNK0_PROGRAM_LIMIT = 0x80
IBNK_PROGRAM_LIMIT = 0xF0
POINT_SIZE = size_of(ibnk.EnvelopePoint)
STOP: Table = ((MODE_STOP, 0, 0),)
DRUM_SLOTS = (DRUM_OSCILLATOR,)
ONE_ENVELOPE = "JAudio programs share one envelope. Used the first region's envelope"
ONE_PAN = "JAudio programs share one pan. Used the first region's pan"


@dataclass(slots=True)
class JaudioBank:
    """Hold encoded bank and wave-system files with their packed AW samples."""

    bank: bytes
    system: bytes
    waves: bytes
    warnings: list[str] = field(default_factory=list)


def bank_version(family: Family, versions: Sequence[int] = ()) -> int:
    """Select version 0 for JAudio1. JAudio2 keeps a sole observed version or defaults to version 1."""
    if family is Family.JAUDIO1:
        return ibnk0.VERSION

    found = set(versions)
    return found.pop() if len(found) == 1 else ibnk.VERSION


def written(
    bank: Bank,
    family: Family,
    bank_id: int,
    system_id: int,
    wave_file: str,
    *,
    gain: float = 1.0,
    version: int | None = None,
) -> JaudioBank:
    """Encode a bank for one JAudio generation.

    Args:
        wave_file: AW filename stored in the wave system.
        gain: Linear multiplier applied to instrument volume.
        version: IBNK layout version. None uses the family default.

    Raises:
        WriteError: If the program count exceeds the selected layout's limit.
    """
    if version is None:
        version = bank_version(family)

    limit = IBNK0_PROGRAM_LIMIT if version == ibnk0.VERSION else IBNK_PROGRAM_LIMIT
    if len(bank.programs) > limit:
        raise WriteError(
            f"ibnk version {version} bank {bank_id!r} has {len(bank.programs)} programs, maximum is {limit}"
        )

    waves = [bank.waves.audio(index) for index in range(len(bank.waves))]
    system, data = _wave_system(waves, family, system_id, wave_file)
    warnings: list[str] = []
    shapes = [
        None if shape is None else replace(shape, gain=gain)
        for shape in (_shape(program, warnings) for program in bank.programs)
    ]
    if version == ibnk0.VERSION:
        stored = ibnk0.write(_bank0(bank, shapes, bank_id, system_id))
    else:
        stored = ibnk.write(_bank1(bank, shapes, bank_id, system_id))

    return JaudioBank(stored, wsys.write(system), data, list(dict.fromkeys(warnings)))


def read_back(files: JaudioBank, family: Family) -> Bank:
    """Decode generated files through the target generation's bank adapter."""
    system = wsys.read(files.system)
    if family is Family.JAUDIO1:
        group = jaudio1_banks.SystemGroup(system, 0, files.waves)
        waves = jaudio1_banks.NumberedWaves(jaudio1_banks.WaveSystemsData([group]))
        return jaudio1_banks.bank_of(ibnk0.read(files.bank), waves)

    numbered = jaudio2_banks.WaveSystemWaves(system, [files.waves])
    return jaudio2_banks.bank_of(ibnks.read(files.bank), numbered)


def _wave_system(waves: Sequence[Audio], family: Family, system_id: int, wave_file: str) -> tuple[wsys.Wsys, bytes]:
    records: list[wsys.Wave] = []
    payloads: list[bytes] = []
    word = RECORD_WORDS.get(family, wsys.Wave().unknown_0x28)
    for audio in waves:
        record, data = _encoded(audio, family is not Family.JAUDIO1, word)
        records.append(record)
        payloads.append(data)

    packed, offsets = aw.pack(payloads)
    placed = [_with_offset(record, offset) for record, offset in zip(records, offsets, strict=True)]
    ids = [wsys.WaveId(group_index=0, wave_id=index) for index in range(len(waves))]
    system = wsys.Wsys(wsys_id=system_id, groups=[wsys.WaveGroup(wave_file, placed)], scenes=[wsys.Scene(cdf=ids)])
    return system, packed


def _encoded(audio: Audio, truncate_loop_tail: bool, record_word: int) -> tuple[wsys.Wave, bytes]:
    samples: SampleArray = audio.channels[0] if audio.channel_count == 1 else pcm.mix_down(audio.channels)
    loop = audio.loop
    if loop is not None and truncate_loop_tail:
        samples = samples[: loop[1]]

    count = audio.sample_count
    loop_start = None if loop is None else loop[0]
    encoded = afc.encode_wave(samples, wsys.FORMAT_ADPCM4, loop_start=loop_start)
    record = wsys.Wave(
        wave_format=wsys.FORMAT_ADPCM4,
        base_key=BASE_KEY,
        sample_rate=float(audio.sample_rate),
        length=len(encoded.data),
        loop_flag=0 if loop is None else wsys.LOOPS,
        loop_start=0 if loop is None else loop[0],
        loop_end=count if loop is None else loop[1],
        sample_count=count,
        last=encoded.last,
        penult=encoded.penult,
        unknown_0x28=record_word,
    )
    return record, encoded.data


def _with_offset(record: wsys.Wave, offset: int) -> wsys.Wave:
    record.offset = offset
    return record


@dataclass(frozen=True, slots=True)
class _Shape:
    oscillators: tuple[Oscillator, ...]
    effects: tuple[Effect, ...]
    use_oscillator_volume: bool
    is_drum_set: bool = False
    gain: float = 1.0


def _shape(program: Program | None, warnings: list[str]) -> _Shape | None:
    instruments = [region.instrument for key_region in program or () for region in key_region.velocities]
    if not instruments:
        return None

    first = instruments[0]
    shapes = {_envelope_of(each) for each in instruments}
    if len(shapes) > 1:
        warnings.append(ONE_ENVELOPE)

    if len({_pan_of(each) for each in instruments}) > 1:
        warnings.append(ONE_PAN)

    found = first.oscillators
    if found is not None:
        drums = all(each.oscillators is not None and each.oscillators.slots == DRUM_SLOTS for each in instruments)
        return _Shape(found.slots, found.effects, use_oscillator_volume=True, is_drum_set=drums)

    effects: tuple[Effect, ...] = ()
    if first.pan != PAN_CENTER:
        # A zero-range random effect adds its base minus 0.5 to the pan.
        effects = (RandomEffect(TARGET_PAN, first.pan / FULL_VOLUME, 0.0),)

    return _Shape((table_oscillator(first),), effects, use_oscillator_volume=False)


def _envelope_of(instrument: Instrument) -> object:
    if instrument.oscillators is not None:
        return instrument.oscillators.slots

    parts = (instrument.attack, instrument.hold, instrument.decay)
    return (*parts, instrument.sustain, instrument.release)


def _pan_of(instrument: Instrument) -> float:
    if instrument.oscillators is not None:
        return instrument.oscillators.pan

    return instrument.pan


def table_oscillator(instrument: Instrument) -> Oscillator:
    level = envelope.sustain_level(instrument.sustain)
    sustain = 10 ** (level / 200) if instrument.sustain else 0.0
    attack = _ticks(envelope.attack_milliseconds(instrument.attack))
    hold = _ticks(envelope.hold_milliseconds(instrument.hold))
    decay_time = envelope.fall_milliseconds(envelope.FULL_LEVEL, level, instrument.decay)
    release_time = envelope.fall_milliseconds(level, envelope.SILENCE, instrument.release)
    stored = min(round(sustain * LEVEL_ONE), MAX_LEVEL)
    attack_table: Table = (
        (CURVE_SQUARE, attack, MAX_LEVEL),
        (CURVE_LINEAR, hold, MAX_LEVEL),
        (CURVE_EXPONENTIAL, _ticks(decay_time), stored),
        (MODE_HOLD, 0, 0),
    )
    release_table: Table = ((CURVE_EXPONENTIAL, max(_ticks(release_time), 1), 0), (MODE_STOP, 0, 0))
    return Oscillator(TARGET_VOLUME, 1.0, attack_table, release_table)


def _ticks(milliseconds: float) -> int:
    if not math.isfinite(milliseconds):
        return MAX_TICKS

    ticks = round(milliseconds * TICKS_PER_SECOND / envelope.MILLISECONDS_PER_SECOND)
    return min(max(ticks, 0), MAX_TICKS)


def _volume(instrument: Instrument, shape: _Shape) -> float:
    if shape.use_oscillator_volume and instrument.oscillators is not None:
        return instrument.oscillators.volume * shape.gain

    return instrument.volume / FULL_VOLUME * shape.gain


def _pitch(instrument: Instrument) -> float:
    return instrument.tune * 2 ** ((BASE_KEY - instrument.original_key) / 12)


_Span = tuple[int, Instrument | None]


def _spans(ranges: Sequence[tuple[range, Instrument | None]]) -> list[_Span]:
    """Convert explicit ranges to inclusive upper bounds. Fill gaps with silent regions."""
    spans: list[_Span] = []
    next_value = 0
    for values, played in sorted(ranges, key=lambda each: each[0].start):
        if not values:
            continue

        if values.start > next_value:
            spans.append((values.start - 1, None))

        spans.append((values.stop - 1, played))
        next_value = values.stop

    return [(min(top, ALL_VALUES.stop - 1), played) for top, played in spans]


def _velocity_regions(
    regions: Sequence[tuple[range, Instrument]], shape: _Shape, system_id: int
) -> list[ibnk.VelocityRegion]:
    made = []
    for top, played in _spans(regions):
        if played is None:
            region = ibnk.VelocityRegion(top, wsys_id=system_id, wave_id=NO_WAVE)
        else:
            region = ibnk.VelocityRegion(
                top, wsys_id=system_id, wave_id=played.wave, volume=_volume(played, shape), pitch=_pitch(played)
            )

        made.append(region)

    return made


def _key_regions(program: Program, shape: _Shape, system_id: int) -> list[tuple[int, list[ibnk.VelocityRegion]]]:
    by_keys = [(region.keys, region) for region in program]
    made = []
    for top, _ in _spans([(keys, None) for keys, _ in by_keys]):
        key_region = next((each for keys, each in by_keys if keys and keys.stop - 1 == top), None)
        velocities: list[ibnk.VelocityRegion] = [ibnk.VelocityRegion(wsys_id=system_id, wave_id=NO_WAVE)]
        if key_region is not None:
            velocities = _velocity_regions(
                [(each.velocities, each.instrument) for each in key_region.velocities], shape, system_id
            )

        made.append((top, velocities))

    return made


class _Records1:
    def __init__(self, bank: ibnk.Ibnk) -> None:
        self.bank = bank
        self.tables: dict[Table, int] = {}
        self.oscillators: dict[Oscillator, ibnk.Oscillator] = {}

    def table(self, table: Table | None) -> int:
        points = table if table is not None else ((MODE_HOLD, 0, 0),)
        offset = self.tables.get(points)
        if offset is None:
            offset = len(self.bank.envelope_points) * POINT_SIZE
            self.bank.envelope_points += [ibnk.EnvelopePoint(mode, time, value) for mode, time, value in points]
            self.tables[points] = offset

        return offset

    def oscillator(self, oscillator: Oscillator) -> ibnk.Oscillator:
        made = self.oscillators.get(oscillator)
        if made is None:
            attack = self.table(oscillator.attack)
            release = attack
            if not oscillator.release_continues:
                release = self.table(oscillator.release or STOP)

            made = ibnk.Oscillator(
                target=oscillator.target,
                rate=oscillator.rate,
                attack_envelope=attack,
                release_envelope=release,
                scale=oscillator.scale,
                vertex=oscillator.vertex,
            )
            self.bank.oscillators.append(made)
            self.oscillators[oscillator] = made

        return made

    def effect(self, effect: Effect) -> ibnk.Effect:
        made: ibnk.Effect
        if isinstance(effect, RandomEffect):
            made = ibnk.Rand(target=effect.target, base=effect.base, range=effect.range)
            self.bank.rands.append(made)
        else:
            made = _sense(effect)
            self.bank.senses.append(made)

        return made


def _sense(effect: SenseEffect) -> ibnk.Sense:
    return ibnk.Sense(
        target=effect.target,
        sense_type=effect.sense,
        max_point=effect.max_point,
        start_level=effect.start_level,
        end_level=effect.end_level,
    )


def _bank1(bank: Bank, shapes: list[_Shape | None], bank_id: int, system_id: int) -> ibnk.Ibnk:
    made = ibnk.Ibnk(bank_id=bank_id)
    records = _Records1(made)
    for program, shape in zip(bank.programs, shapes, strict=True):
        if program is None or shape is None:
            made.programs.append(None)
            continue

        if shape.is_drum_set:
            drum_set = _drum_set(program, records, system_id, shape.gain)
            made.drum_sets.append(drum_set)
            made.programs.append(drum_set)
            continue

        instrument = ibnk.Instrument(
            oscillators=[records.oscillator(each) for each in shape.oscillators],
            effects=[records.effect(each) for each in shape.effects],
            key_regions=[
                ibnk.KeyRegion(top, velocities) for top, velocities in _key_regions(program, shape, system_id)
            ],
        )
        made.instruments.append(instrument)
        made.programs.append(instrument)

    return made


def _drum_set(program: Program, records: _Records1, system_id: int, gain: float) -> ibnk.DrumSet:
    keys: list[ibnk.PercussionKey | None] = []
    for key_region in program:
        for key in key_region.keys:
            regions = [(each.velocities, each.instrument) for each in key_region.velocities]
            first = regions[0][1]
            shape = first.oscillators
            assert shape is not None
            velocities = []
            for top, played in _spans(regions):
                region = ibnk.VelocityRegion(top, wsys_id=system_id, wave_id=NO_WAVE)
                if played is not None and played.oscillators is not None:
                    region = ibnk.VelocityRegion(
                        top,
                        wsys_id=system_id,
                        wave_id=played.wave,
                        volume=played.oscillators.volume * gain,
                        pitch=played.tune,
                    )

                velocities.append(region)

            sound = ibnk.PercussionKey(
                pan=round(shape.pan * FULL_VOLUME),
                release=shape.direct_release,
                effects=[records.effect(each) for each in shape.effects],
                velocities=velocities,
            )
            keys += [None] * (key - len(keys))
            keys.append(sound)
            records.bank.percussion_keys.append(sound)

    return ibnk.DrumSet(keys)


def _bank0(bank: Bank, shapes: list[_Shape | None], bank_id: int, system_id: int) -> ibnk0.Ibnk0:
    made = ibnk0.Ibnk0(bank_id=bank_id)
    envelopes: dict[Table, ibnk0.Envelope] = {}
    oscillators: dict[Oscillator, ibnk0.Oscillator] = {}

    def table(points: Table | None) -> ibnk0.Envelope | None:
        if points is None:
            return None

        found = envelopes.get(points)
        if found is None:
            found = ibnk0.Envelope([ibnk.EnvelopePoint(*point) for point in points])
            envelopes[points] = found
            made.envelopes.append(found)

        return found

    def oscillator(each: Oscillator) -> ibnk0.Oscillator:
        found = oscillators.get(each)
        if found is None:
            attack = table(each.attack)
            release = attack if each.release_continues else table(each.release)
            found = ibnk0.Oscillator(each.target, each.rate, attack, release, each.scale, each.vertex)
            oscillators[each] = found
            made.oscillators.append(found)

        return found

    for program, shape in zip(bank.programs, shapes, strict=True):
        if program is None or shape is None:
            made.programs.append(None)
            continue

        instrument = ibnk0.Instrument()
        for slot, each in enumerate(shape.oscillators[: ibnk0.SLOTS]):
            instrument.oscillators[slot] = oscillator(each)

        rands = [each for each in shape.effects if isinstance(each, RandomEffect)]
        senses = [each for each in shape.effects if isinstance(each, SenseEffect)]
        for slot, rand in enumerate(rands[: ibnk0.SLOTS]):
            stored = ibnk0.Rand(target=rand.target, base=rand.base, range=rand.range)
            instrument.rands[slot] = stored
            made.rands.append(stored)

        for slot, sense in enumerate(senses[: ibnk0.SLOTS]):
            stored_sense = ibnk0.Sense(
                target=sense.target,
                sense_type=sense.sense,
                max_point=sense.max_point,
                start_level=sense.start_level,
                end_level=sense.end_level,
            )
            instrument.senses[slot] = stored_sense
            made.senses.append(stored_sense)

        instrument.key_regions = [
            ibnk0.KeyRegion(top, velocities) for top, velocities in _key_regions(program, shape, system_id)
        ]
        made.programs.append(instrument)

    return made
