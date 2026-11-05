"""Reproduce the JAudio1 random generator and parameter scale.

Jai1Random advances the engine's 32-bit generator state. Timed parameters use PARAMETER_SCALE when converting between
stored integers and normalized values. JAudio2 uses different constants and a different generator.
"""

from pysar_core.sequence.variables import s32

# Timed parameter integers use a scale of 32768 per unit.
PARAMETER_SCALE = 32768.0

# This seed matches a newly started JAudio1 engine.
RANDOM_STARTS = (0x0001000, 0x0005555)
RANDOM_V0 = 0x13579BDE
RANDOM_V1 = 0x98765432 - (1 << 32)


class Jai1Random:
    def __init__(self, state: tuple[int, int] = RANDOM_STARTS) -> None:
        self.v0, self.v1 = state

    def next(self) -> int:
        value = s32(self.v1 * RANDOM_V1 + (s32(self.v0 * RANDOM_V0) >> 4))
        self.v0 = self.v1
        self.v1 = s32(value + 1)
        return self.v1

    def state(self) -> tuple[int, int]:
        return self.v0, self.v1
