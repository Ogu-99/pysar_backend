"""Convert SEQ ticks to playback times.

clock_of() selects a tick clock or the DS frame clock from the dialect. Clock times are seconds from playback start.
Callers check stopped() before advancing a clock whose tempo or timebase may be zero.
"""

from collections.abc import Iterator
from itertools import islice
from typing import Protocol

from pysar_core.sequence.dialect import Dialect

SECONDS_PER_MINUTE = 60

# The DS runs one tick for each 240 counter units.
COUNTER_PER_TICK = 240

TEMPO_RATIO = 256
TEMPO_RATIO_SHIFT = 8


class Clock(Protocol):
    time: float

    def times(self, tempo: int, timebase: int) -> Iterator[float]:
        """Yield tick times in seconds without advancing the clock."""
        ...

    def advance(self, ticks: int, tempo: int, timebase: int) -> None:
        """Consume ticks at the given tempo and advance to the next tick."""
        ...

    def stopped(self, tempo: int, timebase: int) -> bool:
        """Report whether the current tempo and timebase prevent further ticks."""
        ...


def clock_of(dialect: Dialect) -> Clock:
    if dialect.frame_seconds is None:
        return TickClock()

    return FrameClock(dialect.frame_seconds)


class TickClock:
    def __init__(self) -> None:
        self.time = 0.0

    def times(self, tempo: int, timebase: int) -> Iterator[float]:
        step = SECONDS_PER_MINUTE / (timebase * tempo)
        time = self.time
        while True:
            yield time
            time += step

    def advance(self, ticks: int, tempo: int, timebase: int) -> None:
        for time in islice(self.times(tempo, timebase), 1, ticks + 1):
            self.time = time

    def stopped(self, tempo: int, timebase: int) -> bool:
        return timebase * tempo == 0


class FrameClock:
    def __init__(self, frame_seconds: float) -> None:
        self.frame_seconds = frame_seconds
        self.frame = 0
        self.counter = COUNTER_PER_TICK
        self.time = 0.0

    def times(self, tempo: int, timebase: int) -> Iterator[float]:
        frame, counter = self.frame, self.counter
        while True:
            yield frame * self.frame_seconds
            frame, counter = _after_tick(frame, counter, tempo)

    def advance(self, ticks: int, tempo: int, timebase: int) -> None:
        for _ in range(ticks):
            self.frame, self.counter = _after_tick(self.frame, self.counter, tempo)

        self.time = self.frame * self.frame_seconds

    def stopped(self, tempo: int, timebase: int) -> bool:
        return _increment(tempo) == 0


def _after_tick(frame: int, counter: int, tempo: int) -> tuple[int, int]:
    counter -= COUNTER_PER_TICK
    if counter >= COUNTER_PER_TICK:
        return frame, counter

    increment = _increment(tempo)
    frames = -((counter - COUNTER_PER_TICK) // increment)
    return frame + frames, counter + frames * increment


def _increment(tempo: int) -> int:
    return tempo * TEMPO_RATIO >> TEMPO_RATIO_SHIFT
