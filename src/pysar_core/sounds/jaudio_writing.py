import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TypeVar

from pysar_core.binary.structs import size_of
from pysar_core.codec import afc, pcm
from pysar_core.codec.audio import Audio
from pysar_core.errors import UnsupportedError, WriteError
from pysar_core.formats.jaudio import afc as afc_stream
from pysar_core.formats.jaudio import aw, ibnk, wsys
from pysar_core.sequence.commands import FULL_VOLUME, PAN_CENTER
from pysar_core.sounds import envelope
from pysar_core.sounds.banks import (
    ALL_VALUES,
    Bank,
    BankFiles,
    Instrument,
    KeyRegion,
    Program,
    ProgramKind,
)
from pysar_core.sounds.jaudio_banks import DRUM_PAN_RANGE, PROGRAMS
from pysar_core.sounds.oscillators import (
    LEVEL_ONE,
    MODE_HOLD,
    MODE_STOP,
    TARGET_VOLUME,
    TICKS_PER_SECOND,
    Effect,
    Oscillator,
    Oscillators,
    RandomEffect,
    Table,
)
from pysar_core.sounds.programs import check_bank_programs
from pysar_core.sounds.waves import DSP_ADPCM

NO_WAVE = 0xFFFF
LINEAR = 0
FALLING = 3
FULL_LEVEL = LEVEL_ONE - 1
MAX_TICKS = 0x7FFF
MILLISECONDS = 1000
DECIBEL_STEPS = 200
RECORD_UNKNOWN = 0x70
RECORD_WORD = 0x18
SEMITONE = 2 ** (1 / 12)
R = TypeVar("R")
DEFAULT_FORMAT = wsys.FORMAT_ADPCM4
PCM16_CODE = 1


def adsr_oscillator(instrument: Instrument) -> Oscillator:
    attack = _ticks(envelope.attack_milliseconds(instrument.attack))
    hold = _ticks(envelope.hold_milliseconds(instrument.hold))
    level = envelope.sustain_level(instrument.sustain)
    sustain = _level(level)
    falling = envelope.fall_milliseconds(envelope.FULL_LEVEL, level, instrument.decay)
    decay = _ticks(falling) if level < envelope.FULL_LEVEL else 0
    points: list[tuple[int, int, int]] = [(LINEAR, attack, FULL_LEVEL)]
    if hold:
        points.append((LINEAR, hold, FULL_LEVEL))

    if decay:
        points.append((FALLING, decay, sustain))

    points.append((MODE_HOLD, 0, 0))
    released = envelope.fall_milliseconds(level, envelope.SILENCE, instrument.release)
    release = ((FALLING, _ticks(released), 0), (MODE_STOP, 0, 0))
    return Oscillator(TARGET_VOLUME, 1.0, tuple(points), release)


def _ticks(milliseconds: float) -> int:
    if not math.isfinite(milliseconds):
        return MAX_TICKS

    ticks = round(milliseconds * TICKS_PER_SECOND / MILLISECONDS)
    return max(0, min(MAX_TICKS, ticks))


def _level(steps: int) -> int:
    if steps <= envelope.SILENCE:
        return 0

    return max(0, min(FULL_LEVEL, round(LEVEL_ONE * 10 ** (steps / DECIBEL_STEPS))))


#
# Programs
#


@dataclass(slots=True)
class PlayedWave:
    wave_id: int
    base_key: int


WaveOf = Callable[[Instrument], PlayedWave | None]


@dataclass(slots=True)
class IbnkBuilder:
    bank: ibnk.Ibnk
    wave_of: WaveOf
    warnings: list[str] = field(default_factory=list)
    _tables: dict[Table, int] = field(default_factory=dict)
    _oscillators: dict[tuple[object, ...], ibnk.Oscillator] = field(
        default_factory=dict
    )

    def __post_init__(self) -> None:
        for oscillator in self.bank.oscillators:
            for offset in (oscillator.attack_envelope, oscillator.release_envelope):
                try:
                    points = self.bank.envelope(offset)
                except ValueError:
                    continue

                table = tuple((each.mode, each.time, each.value) for each in points)
                self._tables.setdefault(table, offset)

            self._oscillators.setdefault(_record_key(oscillator), oscillator)

    def program(self, program: Program | None, kind: ProgramKind | None) -> ibnk.Program | None:
        if not program:
            return None

        if kind is ProgramKind.DRUM_SET:
            return self.drum_set(program)

        return self.instrument(program)

    def instrument(self, program: Program) -> ibnk.Instrument:
        regions = [
            region.instrument
            for key_region in program
            for region in key_region.velocities
        ]
        first = regions[0]
        shape = first.oscillators or Oscillators((adsr_oscillator(first),))
        if any(_shape(each) != _shape(first) for each in regions[1:]):
            self.warn("Regions of an instrument shape their notes like its first one.")

        if any(each.pan != PAN_CENTER for each in regions):
            self.warn("Instruments of JAudio2 play in the middle, only drums pan.")

        made = ibnk.Instrument(
            oscillators=[self.oscillator(each) for each in shape.slots],
            effects=[self.effect(each) for each in shape.effects],
        )
        for keys, key_region in _spans([(each.keys, each) for each in program]):
            velocities = [] if key_region is None else self.velocities(key_region)
            made.key_regions.append(ibnk.KeyRegion(keys.stop - 1, velocities))

        return made

    def velocities(self, key_region: KeyRegion) -> list[ibnk.VelocityRegion]:
        made = []
        spans = _spans([(each.velocities, each) for each in key_region.velocities])
        for velocities, region in spans:
            top = velocities.stop - 1
            if region is None:
                made.append(ibnk.VelocityRegion(top, wave_id=NO_WAVE))
                continue

            instrument = region.instrument
            wave = self.wave_of(instrument)
            if wave is None:
                made.append(ibnk.VelocityRegion(top, wave_id=NO_WAVE))
                continue

            shifted = SEMITONE ** (wave.base_key - instrument.original_key)
            made.append(
                ibnk.VelocityRegion(
                    top,
                    wave_id=wave.wave_id,
                    volume=_volume(instrument),
                    pitch=instrument.tune * shifted,
                )
            )

        return made

    def drum_set(self, program: Program) -> ibnk.DrumSet:
        made = ibnk.DrumSet()
        for key_region in program:
            for key in key_region.keys:
                while len(made.keys) <= key:
                    made.keys.append(None)

                made.keys[key] = self.drum(key_region, key)

        return made

    def drum(self, key_region: KeyRegion, key: int) -> ibnk.PercussionKey:
        first = key_region.velocities[0].instrument
        shape = first.oscillators
        sound = ibnk.PercussionKey(
            pan=max(0, min(DRUM_PAN_RANGE, round(first.pan))),
            release=0 if shape is None else shape.direct_release,
            effects=[]
            if shape is None
            else [self.effect(each) for each in shape.effects],
        )
        spans = _spans([(each.velocities, each) for each in key_region.velocities])
        for velocities, region in spans:
            top = velocities.stop - 1
            wave = None if region is None else self.wave_of(region.instrument)
            if region is None or wave is None:
                sound.velocities.append(ibnk.VelocityRegion(top, wave_id=NO_WAVE))
                continue

            instrument = region.instrument
            shifted = SEMITONE ** (key - instrument.original_key)
            sound.velocities.append(
                ibnk.VelocityRegion(
                    top,
                    wave_id=wave.wave_id,
                    volume=_volume(instrument),
                    pitch=instrument.tune * shifted,
                )
            )

        return sound

    def oscillator(self, oscillator: Oscillator) -> ibnk.Oscillator:
        attack = self.table(oscillator.attack)
        if oscillator.release_continues:
            release = attack
        else:
            release = self.table(oscillator.release)

        made = ibnk.Oscillator(
            target=oscillator.target,
            rate=oscillator.rate,
            attack_envelope=attack,
            release_envelope=release,
            scale=oscillator.scale,
            vertex=oscillator.vertex,
        )
        found = self._oscillators.get(_record_key(made))
        if found is not None:
            return found

        self._oscillators[_record_key(made)] = made
        return made

    def table(self, table: Table | None) -> int:
        points = table or ((LINEAR, 0, FULL_LEVEL), (MODE_HOLD, 0, 0))
        found = self._tables.get(points)
        if found is not None:
            return found

        offset = len(self.bank.envelope_points) * size_of(ibnk.EnvelopePoint)
        self.bank.envelope_points += [
            ibnk.EnvelopePoint(mode=mode, time=time, value=value)
            for mode, time, value in points
        ]
        self._tables[points] = offset
        return offset

    def effect(self, effect: Effect) -> ibnk.Effect:
        if isinstance(effect, RandomEffect):
            return ibnk.Rand(target=effect.target, base=effect.base, range=effect.range)

        return ibnk.Sense(
            target=effect.target,
            sense_type=effect.sense,
            max_point=effect.max_point,
            start_level=effect.start_level,
            end_level=effect.end_level,
        )

    def warn(self, warning: str) -> None:
        if warning not in self.warnings:
            self.warnings.append(warning)


def _record_key(oscillator: ibnk.Oscillator) -> tuple[object, ...]:
    return (
        oscillator.target,
        oscillator.rate,
        oscillator.attack_envelope,
        oscillator.release_envelope,
        oscillator.scale,
        oscillator.vertex,
    )


def _shape(instrument: Instrument) -> object:
    shape = instrument.oscillators
    if shape is None:
        return (
            instrument.attack,
            instrument.hold,
            instrument.decay,
            instrument.sustain,
            instrument.release,
        )

    return shape.slots, shape.effects


def _volume(instrument: Instrument) -> float:
    shape = instrument.oscillators
    if shape is not None:
        return shape.volume

    return instrument.volume / FULL_VOLUME


def _spans(regions: Sequence[tuple[range, R]]) -> list[tuple[range, R | None]]:
    spans: list[tuple[range, R | None]] = []
    low = ALL_VALUES.start
    for values, region in sorted(regions, key=lambda each: each[0].start):
        if values.start > low:
            spans.append((range(low, values.start), None))

        if values.stop > max(low, values.start):
            spans.append((range(max(low, values.start), values.stop), region))
            low = values.stop

    return spans


#
# New banks
#


def write_bank(bank: Bank, *, sample_format: int | None = None, closely: bool = False) -> BankFiles:
    check_bank_programs(bank)
    if sample_format not in (None, PCM16_CODE, DSP_ADPCM, afc_stream.FORMAT_ADPCM):
        raise UnsupportedError(f"JAudio banks cannot encode sample format {sample_format}.")

    wave_format = wsys.FORMAT_PCM16 if sample_format == PCM16_CODE else DEFAULT_FORMAT
    waves: dict[int, PlayedWave] = {}

    def wave_of(instrument: Instrument) -> PlayedWave | None:
        index = instrument.wave
        if not 0 <= index < len(bank.waves):
            return None

        found = waves.get(index)
        if found is None:
            found = waves[index] = PlayedWave(len(waves), instrument.original_key)

        return found

    builder = IbnkBuilder(ibnk.Ibnk(), wave_of)
    programs = bank.programs[:PROGRAMS]
    if len(bank.programs) > PROGRAMS:
        builder.warn(f"JAudio2's banks play programs up to {PROGRAMS - 1}.")

    for number, program in enumerate(programs):
        builder.bank.programs.append(builder.program(program, bank.kind(number)))

    encoded = [
        _encoded_wave(bank.waves.audio(index), wave.base_key, wave_format, closely)
        for index, wave in sorted(waves.items(), key=lambda pair: pair[1].wave_id)
    ]
    data, offsets = aw.pack([wave_data for _, wave_data in encoded])
    records = [
        _placed(record, offset, len(wave_data))
        for (record, wave_data), offset in zip(encoded, offsets, strict=True)
    ]
    scene = wsys.Scene([wsys.WaveId(0, wave_id) for wave_id in range(len(records))])
    system = wsys.Wsys(groups=[wsys.WaveGroup("", records)], scenes=[scene])
    return BankFiles(
        ibnk.write(builder.bank), wsys.write(system) + data, builder.warnings
    )


def _encoded_wave(audio: Audio, base_key: int, wave_format: int, closely: bool) -> tuple[wsys.Wave, bytes]:
    audio.check()
    count = audio.sample_count
    if not count:
        raise WriteError("A wave of the bank has no samples.")

    samples = (
        audio.channels[0] if audio.channel_count == 1 else pcm.mix_down(audio.channels)
    )
    loop = audio.loop
    if loop is not None:
        samples = samples[: loop[1]]

    loop_start = None if loop is None else loop[0]
    encoded = afc.encode_wave(
        samples, wave_format, loop_start=loop_start, closely=closely
    )
    record = wsys.Wave(
        RECORD_UNKNOWN,
        wave_format=wave_format,
        base_key=max(0, min(127, base_key)),
        sample_rate=float(audio.sample_rate),
        loop_flag=0 if loop is None else wsys.LOOPS,
        loop_start=0 if loop is None else loop[0],
        loop_end=count if loop is None else loop[1],
        sample_count=count,
        last=encoded.last,
        penult=encoded.penult,
        unknown_0x28=RECORD_WORD,
    )
    return record, encoded.data


def _placed(record: wsys.Wave, offset: int, length: int) -> wsys.Wave:
    record.offset, record.length = offset, length
    return record


def split_waves(waves: bytes) -> tuple[bytes, bytes]:
    if not wsys.is_wsys(waves):
        raise WriteError("The waves of a JAudio2 bank start with its wave system.")

    size = int.from_bytes(waves[4:8], "big")
    if not wsys.HEADER_SIZE <= size <= len(waves):
        raise WriteError(
            f"The bank's wave system declares {size} bytes, "
            f"outside its {len(waves)} bytes of wave data."
        )

    return waves[:size], waves[size:]
