"""Build JAudio2 instrument banks and sample bundles.

write_bank() creates IBNK records with WSYS metadata and AW samples. JAudio1 uses these records as an intermediate.
split_waves() separates the shared WSYS and AW bundle.
"""

import math
import struct
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import TypeVar

from pysar_core.binary.structs import size_of
from pysar_core.codec import afc, pcm
from pysar_core.codec.audio import Audio
from pysar_core.errors import UnsupportedError, WriteError
from pysar_core.formats.jaudio import afc as afc_stream
from pysar_core.formats.jaudio import aw, ibnk, wsys
from pysar_core.sequence.commands import FULL_VOLUME, PAN_CENTER
from pysar_core.sounds import envelope
from pysar_core.sounds.banks import ALL_VALUES, Bank, BankFiles, Instrument, KeyRegion, Program, ProgramKind
from pysar_core.sounds.jaudio2_banks import DRUM_OSCILLATOR, DRUM_PAN_RANGE, PROGRAMS, envelope_of
from pysar_core.sounds.oscillators import (
    DIRECT_RELEASE_CURVE_SHIFT,
    DIRECT_RELEASE_TICKS,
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
    close_envelope,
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
# The attack, hold, decay, sustain and release every drum key reads as, but for its own release
DRUM_ENVELOPE = envelope_of(Oscillators((DRUM_OSCILLATOR,)))
# The curve imported drum keys release on
SAMPLE_CELL = 3


def adsr_oscillator(instrument: Instrument) -> Oscillator:
    """Return the volume oscillator whose closest ADSR envelope is the instrument's.

    Ticks and the sustain level start from their direct conversion. Each moves to the value that reads back as the
    wanted setting. Tables run at rate 1 when that reads back exactly, else at a faster rate with finer ticks. Parts too
    long for one point take several. A few settings still read back one step off, like a fast attack with a release of
    minutes. Hold and decay don't read back while the sustain is full.
    """
    wanted = (instrument.attack, instrument.hold, instrument.decay, instrument.sustain, instrument.release)
    level = envelope.sustain_level(instrument.sustain)
    decay = envelope.fall_milliseconds(envelope.FULL_LEVEL, level, instrument.decay)
    milliseconds = (
        envelope.attack_milliseconds(instrument.attack),
        float(envelope.hold_milliseconds(instrument.hold)),
        decay if level < envelope.FULL_LEVEL else 0.0,
        envelope.fall_milliseconds(level, envelope.SILENCE, instrument.release),
    )
    best: tuple[int, Oscillator] | None = None
    for rate in _rates(max(milliseconds)):
        attack, hold, decay, release = (_ticks(each, rate) for each in milliseconds)
        parts = _Parts(attack, hold, decay, _level(level), release, rate)
        # The sustain goes first because the decay and release read back relative to it
        for name in ("sustain", "attack", "hold", "decay", "release"):
            parts = parts.closest(name, wanted)

        made = parts.oscillator()
        close = close_envelope(made)
        read = (close.attack, close.hold, close.decay, close.sustain, close.release)
        off = sum(abs(first - second) for first, second in zip(read, wanted, strict=True))
        if best is None or off < best[0]:
            best = off, made

        if not off:
            break

    assert best is not None
    return best[1]


ENVELOPE_PARTS = ("attack", "hold", "decay", "sustain", "release")
# The finest table rate. 32 ticks of the oscillator clock pass in a millisecond at it.
FINEST_RATE = 32.0
# Most points one part of an envelope takes
MAX_PIECES = 16
LONGEST_PART = MAX_PIECES * MAX_TICKS


def _rates(longest: float) -> list[float]:
    """Return the table rates to try for an envelope whose longest part takes longest milliseconds."""
    fitting = LONGEST_PART * MILLISECONDS / (TICKS_PER_SECOND * longest) if longest > 0 else FINEST_RATE
    finer = _f32(min(FINEST_RATE, fitting))
    return [1.0, finer] if finer != 1.0 else [1.0]


def _f32(value: float) -> float:
    stored: float = struct.unpack(">f", struct.pack(">f", value))[0]
    return stored


@dataclass(frozen=True, slots=True)
class _Parts:
    """Ticks of each part of an ADSR table and its sustain level out of LEVEL_ONE."""

    attack: int
    hold: int
    decay: int
    sustain: int
    release: int
    rate: float = 1.0

    def oscillator(self) -> Oscillator:
        points = _rise(self.attack)
        points += [(LINEAR, ticks, FULL_LEVEL) for ticks in _pieces(self.hold)]
        if self.sustain < FULL_LEVEL:
            points += _fall(self.decay, envelope.FULL_LEVEL, _steps(self.sustain), self.sustain)

        points.append((MODE_HOLD, 0, 0))
        return Oscillator(TARGET_VOLUME, self.rate, tuple(points), release_table(self.release, self.sustain))

    def closest(self, name: str, wanted: tuple[int, ...]) -> "_Parts":
        def read(value: int) -> int:
            close = close_envelope(replace(self, **{name: value}).oscillator())
            reading: int = getattr(close, name)
            return reading

        setting = wanted[ENVELOPE_PARTS.index(name)]
        top = FULL_LEVEL if name == "sustain" else LONGEST_PART
        return replace(self, **{name: nearest_reading(read, setting, getattr(self, name), top)})


def release_table(ticks: int, sustain: int) -> Table:
    """Return a table that falls to silence over ticks from a sustain level out of LEVEL_ONE."""
    return (*_fall(ticks, _steps(sustain), envelope.SILENCE, 0), (MODE_STOP, 0, 0))


def _steps(level: int) -> float:
    """Return a level out of LEVEL_ONE in decibel steps."""
    return DECIBEL_STEPS * math.log10(level / LEVEL_ONE) if level else envelope.SILENCE


def _pieces(ticks: int) -> list[int]:
    """Split ticks into the fewest points of at most MAX_TICKS each, the longest first."""
    count = -(-ticks // MAX_TICKS)
    return [ticks // count + (index < ticks % count) for index in range(count)] if count else []


def _rise(ticks: int) -> list[tuple[int, int, int]]:
    """Return linear points rising from silence to the peak over ticks. One point for 0 ticks."""
    pieces = _pieces(ticks) or [0]
    return [(LINEAR, each, FULL_LEVEL * (index + 1) // len(pieces)) for index, each in enumerate(pieces)]


def _fall(ticks: int, start: float, end: float, last: int) -> list[tuple[int, int, int]]:
    """Return points falling from start to end decibel steps over ticks, evenly in steps. The last reaches last."""
    pieces = _pieces(ticks) or [0]
    points, done = [], 0
    for each in pieces[:-1]:
        done += each
        points.append((FALLING, each, _level(round(start + (end - start) * done / ticks))))

    return [*points, (FALLING, pieces[-1], last)]


def drum_release_ticks(release: int) -> int:
    """Return the direct release ticks of a drum key that read back nearest a release setting."""
    sustain = envelope.sustain_level(DRUM_ENVELOPE[3])
    milliseconds = envelope.fall_milliseconds(sustain, envelope.SILENCE, release)
    estimate = round(min(milliseconds * TICKS_PER_SECOND / MILLISECONDS, DIRECT_RELEASE_TICKS))

    def read(ticks: int) -> int:
        return close_envelope(DRUM_OSCILLATOR, ticks).release

    return nearest_reading(read, release, estimate, DIRECT_RELEASE_TICKS)


def nearest_reading(read: Callable[[int], int], wanted: int, estimate: int, top: int) -> int:
    """Return the value from 0 through top whose reading is closest to wanted.

    The reading must rise or fall steadily with the value. Ties go to the value nearest the estimate.
    """
    estimate = max(0, min(top, estimate))
    if read(estimate) == wanted:
        return estimate

    rising = read(top) >= read(0)
    low, high = 0, top
    while low < high:
        middle = (low + high) // 2
        reading = read(middle)
        if (reading >= wanted) if rising else (reading <= wanted):
            high = middle
        else:
            low = middle + 1

    candidates = [each for each in (low - 1, low) if 0 <= each <= top]
    return min(candidates, key=lambda each: (abs(read(each) - wanted), abs(each - estimate)))


def _ticks(milliseconds: float, rate: float = 1.0) -> int:
    if not math.isfinite(milliseconds):
        return LONGEST_PART

    ticks = round(milliseconds * TICKS_PER_SECOND * rate / MILLISECONDS)
    return max(0, min(LONGEST_PART, ticks))


def _level(steps: int) -> int:
    if steps <= envelope.SILENCE:
        return 0

    return max(0, min(FULL_LEVEL, round(LEVEL_ONE * 10 ** (steps / DECIBEL_STEPS))))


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
    _oscillators: dict[tuple[object, ...], ibnk.Oscillator] = field(default_factory=dict)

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

        if kind is ProgramKind.DRUM_SET or (kind is None and plays_like_drums(program)):
            return self.drum_set(program)

        return self.instrument(program)

    def instrument(self, program: Program) -> ibnk.Instrument:
        regions = [region.instrument for key_region in program for region in key_region.velocities]
        first = regions[0]
        shape = first.oscillators or Oscillators((adsr_oscillator(first),))
        if any(_shape(each) != _shape(first) for each in regions[1:]):
            self.warn("instrument regions use the first region's envelope and effects")

        if any(each.pan != PAN_CENTER for each in regions):
            self.warn("instrument panning omitted: JAudio2 supports panning only for drums")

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
                    top, wave_id=wave.wave_id, volume=_volume(instrument), pitch=instrument.tune * shifted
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
        release = SAMPLE_CELL << DIRECT_RELEASE_CURVE_SHIFT | drum_release_ticks(first.release)
        sound = ibnk.PercussionKey(
            pan=max(0, min(DRUM_PAN_RANGE, round(first.pan))),
            release=release if shape is None else shape.direct_release,
            effects=[] if shape is None else [self.effect(each) for each in shape.effects],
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
                    top, wave_id=wave.wave_id, volume=_volume(instrument), pitch=instrument.tune * shifted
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
            ibnk.EnvelopePoint(mode=mode, time=time, value=value) for mode, time, value in points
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


def plays_like_drums(program: Program) -> bool:
    """Tell whether a program without a kind is a kit only a drum set stores as it plays.

    Its regions are a key wide and differ in pan or release. Their envelopes are those of drum keys but for the release.
    """
    regions = [region.instrument for key_region in program for region in key_region.velocities]
    one_key = all(len(key_region.keys) == 1 for key_region in program)
    drum_like = all((each.attack, each.hold, each.decay, each.sustain) == DRUM_ENVELOPE[:4] for each in regions)
    apart = len({each.pan for each in regions}) > 1 or len({each.release for each in regions}) > 1
    return one_key and drum_like and (apart or any(each.pan != PAN_CENTER for each in regions))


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
        return (instrument.attack, instrument.hold, instrument.decay, instrument.sustain, instrument.release)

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


def write_bank(bank: Bank, *, sample_format: int | None = None, closely: bool = False) -> BankFiles:
    check_bank_programs(bank)
    if sample_format not in (None, PCM16_CODE, DSP_ADPCM, afc_stream.FORMAT_ADPCM):
        raise UnsupportedError(f"cannot encode JAudio sample format {sample_format!r}")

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
        builder.warn(f"programs above {PROGRAMS - 1} omitted: JAudio2 supports {PROGRAMS} program slots")

    for number, program in enumerate(programs):
        builder.bank.programs.append(builder.program(program, bank.kind(number)))

    encoded = [
        _encoded_wave(bank.waves.audio(index), wave.base_key, wave_format, closely)
        for index, wave in sorted(waves.items(), key=lambda pair: pair[1].wave_id)
    ]
    data, offsets = aw.pack([wave_data for _, wave_data in encoded])
    records = [
        _placed(record, offset, len(wave_data)) for (record, wave_data), offset in zip(encoded, offsets, strict=True)
    ]
    scene = wsys.Scene([wsys.WaveId(0, wave_id) for wave_id in range(len(records))])
    system = wsys.Wsys(groups=[wsys.WaveGroup("", records)], scenes=[scene])
    return BankFiles(ibnk.write(builder.bank), wsys.write(system) + data, builder.warnings)


def _encoded_wave(audio: Audio, base_key: int, wave_format: int, closely: bool) -> tuple[wsys.Wave, bytes]:
    audio.check()
    count = audio.sample_count
    if not count:
        raise WriteError("bank wave has 0 samples, expected at least 1")

    samples = audio.channels[0] if audio.channel_count == 1 else pcm.mix_down(audio.channels)
    loop = audio.loop
    if loop is not None:
        samples = samples[: loop[1]]

    loop_start = None if loop is None else loop[0]
    encoded = afc.encode_wave(samples, wave_format, loop_start=loop_start, closely=closely)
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
        raise WriteError(f"wave bundle starts with {bytes(waves[:4])!r}, expected b'WSYS'")

    size = int.from_bytes(waves[4:8], "big")
    if not wsys.HEADER_SIZE <= size <= len(waves):
        raise WriteError(f"declared WSYS size {size!r} is outside the {len(waves)}-byte wave bundle")

    return waves[:size], waves[size:]
