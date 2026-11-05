"""Compensate for missing sample filters when porting sequences to Wii.

compensated() filters bank waves for pitches where the source renderer applies a low-pass filter that Wii lacks.
Programs are split into key regions as needed. Filtered waves retain their sample rate and loop boundaries.
"""

import math
import operator
from array import array
from collections.abc import Iterator
from dataclasses import replace
from itertools import repeat

from pysar_core.codec.audio import Audio, SampleArray
from pysar_core.codec.pcm import NATIVE_ORDER, decode_float
from pysar_core.formats.nw.bnk import INTERPOLATION_POLYPHASE
from pysar_core.pasting.sequences import Played
from pysar_core.rendering.instruments import Instruments
from pysar_core.rendering.systems import SoundSystem
from pysar_core.sounds import banks as sound_banks
from pysar_core.sounds.banks import KeyRegion, VelocityRegion
from pysar_core.sounds.waves import DecodedWaves

# These cutoff ratios and pitch thresholds match native/render/voice_input.c.
CUTOFFS = (0.5, 0.8, 1.0)
LOWEST_ABOVE = 4 / 3
MIDDLE_ABOVE = 1.0
LOWEST, MIDDLE, HIGHEST = range(len(CUTOFFS))


TAPS = 4
TAP_BEFORE = 1
BLACKMAN = (0.42, 0.5, 0.08)
SEMITONES_PER_OCTAVE = 12

FULL_SCALE = 0x8000


def compensated(played: Played, source: SoundSystem, target: SoundSystem) -> Played:
    """Copy banks with prefiltered waves when the target lacks the source resampling filter."""
    if not source.filters_follow_pitch or target.filters_follow_pitch:
        return played

    instruments: list[Instruments | None] = [
        None if each is None else Instruments(_bank(each.bank, source, target)) for each in played.instruments
    ]
    return replace(played, instruments=instruments)


def _bank(bank: sound_banks.Bank, source: SoundSystem, target: SoundSystem) -> sound_banks.Bank:
    filtering = _Filtering(bank, source, target)
    programs = [None if program is None else tuple(filtering.program(program)) for program in bank.programs]
    return sound_banks.Bank(programs, DecodedWaves(filtering.waves))


class _Filtering:
    """Share filtered waves across key regions within one converted bank."""

    def __init__(self, bank: sound_banks.Bank, source: SoundSystem, target: SoundSystem) -> None:
        self.source = source
        self.target = target
        self.waves: list[Audio] = [bank.waves.audio(index) for index in range(len(bank.waves))]

        self.copies: dict[tuple[int, int], int] = {}

    def program(self, program: sound_banks.Program) -> list[KeyRegion]:
        regions: list[KeyRegion] = []
        for key_region in program:
            for key in key_region.keys:
                velocities = tuple(self._velocity_region(region, key) for region in key_region.velocities)
                if regions and _continues(regions[-1], velocities, key):
                    start = regions[-1].keys.start
                    regions[-1] = KeyRegion(range(start, key + 1), velocities)
                else:
                    regions.append(KeyRegion(range(key, key + 1), velocities))

        return regions

    def _velocity_region(self, region: VelocityRegion, key: int) -> VelocityRegion:
        instrument = region.instrument
        if instrument.interpolation != INTERPOLATION_POLYPHASE:
            return region

        wave = self.waves[instrument.wave]
        semitones = (key - instrument.original_key) / SEMITONES_PER_OCTAVE
        speed = wave.sample_rate / self.source.sample_rate
        source_filter = _filter_set(speed * 2**semitones * instrument.tune)
        target_filter = _filter_set(wave.sample_rate / self.target.sample_rate)
        if CUTOFFS[source_filter] >= CUTOFFS[target_filter]:
            return region

        filtered_wave = self.copies.get((instrument.wave, source_filter))
        if filtered_wave is None:
            filtered_wave = self.copies[instrument.wave, source_filter] = len(self.waves)
            self.waves.append(_filtered(wave, _taps(CUTOFFS[source_filter])))

        return replace(region, instrument=replace(instrument, wave=filtered_wave))


def _continues(region: KeyRegion, velocities: tuple[VelocityRegion, ...], key: int) -> bool:
    return region.keys.stop == key and region.velocities == velocities


def _filter_set(ratio: float) -> int:
    if ratio > LOWEST_ABOVE:
        return LOWEST

    return MIDDLE if ratio > MIDDLE_ABOVE else HIGHEST


def _taps(cutoff: float) -> list[float]:
    taps = [cutoff * _sinc(cutoff * x) * _blackman(x) for x in _positions()]
    total = sum(taps)
    return [tap / total for tap in taps]


def _positions() -> list[int]:
    return [tap - TAP_BEFORE for tap in range(TAPS)]


def _sinc(x: float) -> float:
    return 1.0 if x == 0 else math.sin(math.pi * x) / (math.pi * x)


def _blackman(x: float) -> float:
    t = (x + TAPS / 2) / TAPS
    if t <= 0 or t >= 1:
        return 0.0

    first, second, third = BLACKMAN
    return first - second * math.cos(2 * math.pi * t) + third * math.cos(4 * math.pi * t)


def _filtered(audio: Audio, taps: list[float]) -> Audio:
    channels = [_filtered_channel(channel, audio.loop, taps) for channel in audio.channels]
    return Audio(channels, audio.sample_rate, audio.loop)


def _filtered_channel(samples: SampleArray, loop: tuple[int, int] | None, taps: list[float]) -> SampleArray:
    count = len(samples)
    around = _around(samples, loop)
    weighted: Iterator[float] | None = None
    for offset, tap in enumerate(taps):
        shifted = around[offset : offset + count]
        product = map(operator.mul, repeat(tap / FULL_SCALE), shifted)
        weighted = product if weighted is None else map(operator.add, weighted, product)

    sums = array("d", weighted or ())
    return decode_float(memoryview(sums), sums.itemsize, NATIVE_ORDER)


def _around(samples: SampleArray, loop: tuple[int, int] | None) -> SampleArray:
    after = TAPS - TAP_BEFORE - 1
    silence = array(samples.typecode, bytes(samples.itemsize))
    if loop is None:
        return silence * TAP_BEFORE + samples + silence * after

    start, end = loop
    looped = samples[start:end]
    needed = len(samples) + after - end
    repeats = -(-needed // len(looped))
    return silence * TAP_BEFORE + samples[:end] + (looped * repeats)[:needed]
