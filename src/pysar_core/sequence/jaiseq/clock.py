"""Reproduce JAudio2 tick timing on audio subframes.

JaiClock exposes playback times in seconds using the engine's single-precision tempo arithmetic.
The JAudio1 clock subclasses it with that generation's tempo factor and subframe duration.
"""

import math
import struct
from collections.abc import Iterator

from pysar_core.sequence import _clock

_SINGLE = struct.Struct("f")


def f32(value: float) -> float:
    try:
        rounded: float = _SINGLE.unpack(_SINGLE.pack(value))[0]
    except OverflowError:
        return math.copysign(math.inf, value)

    return rounded


# JASDriver::setOutputRate() derives this hardware rate for nominal 32 kHz output.
DAC_RATE = f32(32000.0 * f32(1.0008897))
SUBFRAME_SAMPLES = 80
SUBFRAME_SECONDS = SUBFRAME_SAMPLES / DAC_RATE

TEMPO_FACTOR = f32(4 / 3)
TICK = 1.0
LAST_SUBFRAME = 1 << 62


def ticks_per_subframe(tempo: int, timebase: int) -> float:
    product = f32(TEMPO_FACTOR * f32(timebase * tempo))
    return f32(product / DAC_RATE)


def subframe_time(subframe: int) -> float:
    return subframe * SUBFRAME_SECONDS


class JaiClock:
    def __init__(self) -> None:
        self.subframe = 0
        self.accumulator = TICK
        self.time = 0.0
        self._steps: dict[tuple[int, int], float] = {}

    def times(self, tempo: int, timebase: int) -> Iterator[float]:
        return map(self.time_of, self.subframes(tempo, timebase))

    def time_of(self, subframe: int) -> float:
        return subframe_time(subframe)

    def subframes(self, tempo: int, timebase: int) -> Iterator[int]:
        yield self.subframe
        for subframe, _ in self._states(tempo, timebase):
            yield subframe

    def advance(self, ticks: int, tempo: int, timebase: int) -> None:
        # Zero tempo freezes the clock at its last tick.
        step = self._step(tempo, timebase)
        state = _clock.advance(self.subframe, self.accumulator, step, ticks)
        self.subframe, self.accumulator, _ = state
        self.time = self.time_of(self.subframe)

    def ticks_before(self, end: float, ticks: int, tempo: int, timebase: int) -> int:
        limit = self._first_subframe_at(end)
        step = self._step(tempo, timebase)
        return _clock.count(self.subframe, self.accumulator, step, True, ticks, limit)

    def ticks_until(self, last: int, most: int | None, tempo: int, timebase: int) -> int:
        step = self._step(tempo, timebase)
        limit = min(last + 1, LAST_SUBFRAME)
        most = LAST_SUBFRAME if most is None else most
        return _clock.count(self.subframe, self.accumulator, step, False, most, limit)

    def stopped(self, tempo: int, timebase: int) -> bool:
        # Tempo changes affect the very next tick rather than the next audio subframe.
        if self._step(tempo, timebase) > 0:
            return False

        return f32(self.accumulator - TICK) < TICK

    def _states(self, tempo: int, timebase: int) -> Iterator[tuple[int, float]]:
        step = self._step(tempo, timebase)
        subframe, accumulator = self.subframe, self.accumulator
        while True:
            later = _clock.advance(subframe, accumulator, step, 1)
            subframe, accumulator, moved = later
            if not moved:
                return

            yield subframe, accumulator

    def _first_subframe_at(self, time: float) -> int:
        if not time > 0:
            return 0

        if math.isinf(time):
            return LAST_SUBFRAME

        # Correct the quotient for floating-point rounding in time_of().
        subframe = min(max(0, math.ceil(time / self.time_of(1)) - 1), LAST_SUBFRAME)
        while subframe < LAST_SUBFRAME and self.time_of(subframe) < time:
            subframe += 1

        while subframe > 0 and not self.time_of(subframe - 1) < time:
            subframe -= 1

        return subframe

    def _step(self, tempo: int, timebase: int) -> float:
        key = (tempo, timebase)
        step = self._steps.get(key)
        if step is None:
            step = self._steps[key] = ticks_per_subframe(tempo, timebase)

        return step
