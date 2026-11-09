"""Fit shared instruments and samples into DS banks.

new_bank() converts a bank into SBNK and SWAR records. Conversion warnings identify settings that DS playback cannot
preserve. stored_instrument() writes regions that already fit DS limits.
"""

import math
from collections.abc import Callable
from dataclasses import dataclass, field, replace

from pysar_core.codec import nitro as codec
from pysar_core.codec.audio import Audio, SampleArray
from pysar_core.errors import WriteError
from pysar_core.formats.nitro import sbnk, swar, swav
from pysar_core.formats.nitro.sbnk import (
    INST_NOISE,
    INST_NULL,
    INST_PCM,
    INST_PSG,
    KEY_SPLIT_RANGES,
    RELEASE_AFTER_IGNORING,
    RELEASE_IGNORING_LENGTH,
    SNDDrumSet,
    SNDInstData,
    SNDInstParam,
    SNDKeySplit,
)
from pysar_core.sequence.commands import FULL_VOLUME
from pysar_core.sequence.tracks import MAX_ENVELOPE
from pysar_core.sounds import envelope
from pysar_core.sounds.banks import ALL_VALUES, Bank, Instrument, Program, ProgramKind
from pysar_core.sounds.programs import check_bank_programs

WaveData = tuple[int, tuple[int, int]]
FIRST_SLOT = 0
HIGHEST_VELOCITY = ALL_VALUES[-1]
SEMITONES_PER_OCTAVE = 12
SAME_PITCH = 0.5
CENTS_PER_OCTAVE = 1200

HOLDS = "envelope holds replaced with slower decay for DS playback"
ALTERNATE_ASSIGNMENTS = "alternate assignments omitted for DS playback"
IGNORED_RELEASES = "DS notes that ignore note-off use release 0 instead of their saved release"
VELOCITY_SPLITS = f"velocity splits replaced with the region at velocity {HIGHEST_VELOCITY}"
PSG_VOLUMES = "PSG instrument volume raised to full volume for DS playback"
PSG_TUNES = "PSG tuning rounded to whole semitones for DS playback"
MIXED_WAVES = "multichannel waves mixed down to mono for DS playback"
LOWER_RATES = f"sample rates lowered to fit DS loop starts within {codec.MAX_LOOP_START_WORDS} words"
OTHER_RATES = "sample rates changed to fit DS hardware timers and whole-word loops"


def playable(instrument: Instrument) -> tuple[Instrument, list[str]]:
    values = (instrument.attack, instrument.hold, instrument.decay, instrument.sustain)
    if not all(0 <= value <= MAX_ENVELOPE for value in (*values, instrument.release)):
        raise WriteError(
            f"envelope values must be from 0 through {MAX_ENVELOPE}, got {(*values, instrument.release)!r}"
        )

    changes = []
    if instrument.hold:
        decay = _decay_with_hold(instrument)
        instrument = replace(instrument, hold=0, decay=decay)
        changes.append(HOLDS)

    if instrument.alternate_assign:
        instrument = replace(instrument, alternate_assign=0)
        changes.append(ALTERNATE_ASSIGNMENTS)

    if instrument.ignores_note_off and instrument.release != RELEASE_AFTER_IGNORING:
        instrument = replace(instrument, release=RELEASE_AFTER_IGNORING)
        changes.append(IGNORED_RELEASES)

    return instrument, changes


def _decay_with_hold(instrument: Instrument) -> int:
    sustain = envelope.sustain_level(instrument.sustain)
    if sustain >= envelope.FULL_LEVEL:
        return instrument.decay

    fall = envelope.fall_milliseconds(envelope.FULL_LEVEL, sustain, instrument.decay)
    took = fall + envelope.hold_milliseconds(instrument.hold)
    rate = (envelope.FULL_LEVEL - sustain) / took
    return min(range(MAX_ENVELOPE + 1), key=lambda value: abs(envelope.fall_rate(value) - rate))


def stored_instrument(
    program: Program | None, wave_data: Callable[[int], WaveData | None], kind: ProgramKind | None = None
) -> sbnk.Instrument | None:
    if not program:
        return None

    regions = []
    for key_region in program:
        velocities = key_region.velocities
        if len(velocities) != 1 or velocities[0].velocities != ALL_VALUES:
            raise WriteError("banks for DS cannot split keys by velocity")

        instrument, _ = playable(velocities[0].instrument)
        if instrument.volume != FULL_VOLUME:
            raise WriteError(f"instrument volume for DS must be {FULL_VOLUME}, got {instrument.volume!r}")

        if instrument.tune != 1.0:
            raise WriteError(f"instrument tune for DS must be 1.0, got {instrument.tune!r}")

        found = wave_data(instrument.wave)
        if found is None:
            raise WriteError(f"bank has no wave at index {instrument.wave!r}")

        inst_type, wave = found
        data = _inst_data(instrument, inst_type, wave, instrument.original_key)
        regions.append((key_region.keys, data))

    return instrument_of(regions, kind)


@dataclass(slots=True)
class NewBank:
    bank: sbnk.Sbnk
    waves: swar.Swar
    warnings: list[str] = field(default_factory=list)


def new_bank(
    bank: Bank, psg_of: Callable[[int], WaveData | None], *, sample_format: int, closely: bool = False
) -> NewBank:
    check_bank_programs(bank)
    maker = _BankMaker(bank, psg_of)
    instruments = [maker.instrument(number, program) for number, program in enumerate(bank.programs)]
    while instruments and instruments[-1] is None:
        instruments.pop()

    waves = []
    for index, audio in enumerate(maker.wave_audio()):
        fitted = codec.fitted(audio, sample_format)
        wave = codec.encode_wave(fitted, encoding=sample_format, closely=closely)
        if fitted is not audio:
            maker.lowered[index] = wave.param.rate
        elif wave.param.rate != audio.sample_rate:
            maker.resampled[index] = wave.param.rate

        waves.append(swav.write_wave_data(wave))

    contents = sbnk.Sbnk(list(instruments))
    return NewBank(contents, swar.Swar(list(waves)), maker.warnings())


class _BankMaker:
    def __init__(self, bank: Bank, psg_of: Callable[[int], WaveData | None]) -> None:
        self.bank = bank
        self.psg_of = psg_of
        self.psg: dict[int, WaveData | None] = {}
        self.copies: dict[tuple[int, int, int], int] = {}
        self.changed: dict[str, list[int]] = {}
        self.mixed: list[int] = []
        self.lowered: dict[int, int] = {}
        self.resampled: dict[int, int] = {}

    def instrument(self, number: int, program: Program | None) -> sbnk.Instrument | None:
        regions = []
        for key_region in program or ():
            velocities = key_region.velocities
            played = [region.instrument for region in velocities if HIGHEST_VELOCITY in region.velocities]
            if len(velocities) != 1 or velocities[0].velocities != ALL_VALUES:
                self._change(VELOCITY_SPLITS, number)

            if played:
                regions.append((key_region.keys, self._data(number, played[0])))

        return instrument_of(regions) if regions else None

    def _data(self, number: int, instrument: Instrument) -> SNDInstData:
        instrument, changes = playable(instrument)
        for change in changes:
            self._change(change, number)

        key, factor = _key_and_factor(instrument)
        psg = self._psg(instrument.wave)
        if psg is not None:
            if instrument.volume != FULL_VOLUME:
                self._change(PSG_VOLUMES, number)

            if abs(CENTS_PER_OCTAVE * math.log2(factor)) >= SAME_PITCH:
                self._change(PSG_TUNES, number)

            return _inst_data(instrument, *psg, key)

        wave = self._copy(instrument.wave, instrument.volume, factor)
        return _inst_data(instrument, INST_PCM, (wave, FIRST_SLOT), key)

    def _psg(self, wave: int) -> WaveData | None:
        if wave not in self.psg:
            found = self.psg_of(wave)
            if found is None:
                found = psg_wave(self.bank.waves.audio(wave))

            self.psg[wave] = found

        return self.psg[wave]

    def _copy(self, wave: int, volume: int, factor: float) -> int:
        rate = self.bank.waves.summary(wave).sample_rate
        played = round(rate * factor)
        if abs(CENTS_PER_OCTAVE * math.log2(played / rate)) < SAME_PITCH:
            played = rate

        key = (wave, min(max(volume, 0), FULL_VOLUME), played)
        return self.copies.setdefault(key, len(self.copies))

    def wave_audio(self) -> list[Audio]:
        waves = []
        for index, (wave, volume, rate) in enumerate(self.copies):
            audio = self.bank.waves.audio(wave)
            if audio.channel_count > 1:
                self.mixed.append(index)

            samples: SampleArray = codec.mixed_down(audio)
            if volume != FULL_VOLUME:
                samples = codec.scaled(samples, volume, FULL_VOLUME)

            waves.append(Audio([samples], rate, audio.loop))

        return waves

    def warnings(self) -> list[str]:
        found = [f"{message}: {', '.join(map(str, numbers))}" for message, numbers in self.changed.items()]
        if self.mixed:
            waves = ", ".join(map(str, self.mixed))
            found.append(f"{MIXED_WAVES}: {waves}")

        for message, changed in ((LOWER_RATES, self.lowered), (OTHER_RATES, self.resampled)):
            if changed:
                rates = [f"{wave} at {rate} Hz" for wave, rate in changed.items()]
                found.append(f"{message}: {', '.join(rates)}")

        return found

    def _change(self, message: str, number: int) -> None:
        numbers = self.changed.setdefault(message, [])
        if number not in numbers:
            numbers.append(number)


def instrument_of(regions: list[tuple[range, SNDInstData]], kind: ProgramKind | None = None) -> sbnk.Instrument:
    ranges: list[tuple[range, SNDInstData]] = []
    next_key = ALL_VALUES.start
    for keys, data in regions:
        if keys.start > next_key:
            ranges.append((range(next_key, keys.start), _null()))

        ranges.append((keys, data))
        next_key = keys.stop

    highest = [keys.stop - 1 for keys, _ in ranges]
    splits = key_split_fits([keys for keys, _ in regions])
    if kind is ProgramKind.KEY_SPLIT and splits:
        return _key_split(highest, ranges)

    if len(ranges) == 1 and ranges[0][0] == ALL_VALUES:
        return ranges[0][1]

    drums = len(regions) > 1 and all(len(keys) == 1 for keys, _ in regions)
    if kind is not ProgramKind.DRUM_SET and not drums and splits:
        return _key_split(highest, ranges)

    first, last = regions[0][0].start, regions[-1][0].stop
    by_key = {key: data for keys, data in regions for key in keys}
    played = [replace(by_key[key]) if key in by_key else _null() for key in range(first, last)]
    return SNDDrumSet(first, inst_offset=played)


def key_split_fits(keys: list[range]) -> bool:
    """Check whether a DS key split holds regions of these sorted key ranges.

    Gaps before and between them take a range each. A split's first range can't end at key 0.
    """
    count, next_key = 0, ALL_VALUES.start
    for each in keys:
        count += 1 + (each.start > next_key)
        next_key = each.stop

    first = keys[0].start if keys[0].start > ALL_VALUES.start else keys[0].stop
    return count <= KEY_SPLIT_RANGES and first - 1 != 0


def stored_as_drum_set(keys: list[range]) -> bool:
    """Check whether DS banks store a key split of these sorted key ranges as a drum set of a region per key.

    Regions of a key each make a drum set anyway.
    """
    return not key_split_fits(keys) and not all(len(each) == 1 for each in keys)


def _key_split(highest: list[int], ranges: list[tuple[range, SNDInstData]]) -> SNDKeySplit:
    unused = (0,) * (KEY_SPLIT_RANGES - len(ranges))
    return SNDKeySplit((*highest, *unused), [data for _, data in ranges])


def _inst_data(instrument: Instrument, inst_type: int, wave: tuple[int, int], key: int) -> SNDInstData:
    release = instrument.release
    if instrument.ignores_note_off:
        release = RELEASE_IGNORING_LENGTH

    param = SNDInstParam(
        wave=wave,
        original_key=key,
        attack=instrument.attack,
        decay=instrument.decay,
        sustain=instrument.sustain,
        release=release,
        pan=instrument.pan,
    )
    return SNDInstData(inst_type, param)


def _null() -> SNDInstData:
    return SNDInstData(INST_NULL, SNDInstParam())


def _key_and_factor(instrument: Instrument) -> tuple[int, float]:
    tune = instrument.tune if 0 < instrument.tune < math.inf else 1.0
    semitones = round(SEMITONES_PER_OCTAVE * math.log2(tune))
    wanted = instrument.original_key - semitones
    key = min(max(wanted, ALL_VALUES.start), ALL_VALUES[-1])
    factor = tune / 2 ** (semitones / SEMITONES_PER_OCTAVE)
    factor *= 2 ** ((key - wanted) / SEMITONES_PER_OCTAVE)
    return key, factor


def psg_wave(audio: Audio) -> WaveData | None:
    if audio.sample_rate != codec.PSG_RATE or audio.channel_count != 1 or audio.loop is None:
        return None

    audio.check()
    samples = audio.channels[0]
    count = len(samples)
    loop_length = audio.loop[1] - audio.loop[0]
    square_length = len(codec.psg_square(0))
    if count and not count % square_length and not loop_length % square_length:
        for duty in range(codec.PSG_DUTIES):
            if samples == codec.psg_square(duty) * (count // square_length):
                return INST_PSG, (duty, 0)

    noise_repeats, rest = divmod(count, codec.NOISE_PERIOD)
    if (
        noise_repeats
        and not rest
        and not loop_length % codec.NOISE_PERIOD
        and samples == codec.psg_noise() * noise_repeats
    ):
        return INST_NOISE, (0, 0)

    return None
