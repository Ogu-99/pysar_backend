"""Reproduce JAudio1 tick timing on audio subframes.

Jai1Clock uses JAudio1's tempo factor and subframe duration. It shares the clock interface used by JAudio2 playback.
Times are seconds from the start of the sequence.
"""

from pysar_core.sequence.jaiseq.clock import JaiClock, f32

DAC_RATE = 32028.5
SUBFRAME_SAMPLES = 80
SUBFRAME_SECONDS = SUBFRAME_SAMPLES / DAC_RATE
# Dividing tempo times timebase by this value gives ticks per subframe.
TEMPO_DIVISOR = f32(f32(DAC_RATE * 60.0) / 80.0)
TICK = 1.0


def tempo_factor(tempo: int, timebase: int) -> float:
    return f32(f32(f32(timebase) * f32(tempo)) / TEMPO_DIVISOR)


def subframe_time(subframe: int) -> float:
    return subframe * SUBFRAME_SECONDS


class Jai1Clock(JaiClock):
    def __init__(self) -> None:
        super().__init__()
        self.free = True

    def time_of(self, subframe: int) -> float:
        return subframe_time(subframe)

    def _step(self, tempo: int, timebase: int) -> float:
        if self.free:
            return TICK

        key = (tempo, timebase)
        step = self._steps.get(key)
        if step is None:
            step = self._steps[key] = tempo_factor(tempo, timebase)

        return step
