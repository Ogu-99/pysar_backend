from pysar_core.sequence.jaiseq.clock import JaiClock, f32

DAC_RATE = 32028.5
SUBFRAME_SAMPLES = 80
SUBFRAME_SECONDS = SUBFRAME_SAMPLES / DAC_RATE
# tempo x timebase over this many is the ticks of a sub-frame.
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
