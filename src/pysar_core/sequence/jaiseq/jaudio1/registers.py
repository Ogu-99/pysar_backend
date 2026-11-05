from pysar_core.sequence.variables import s32

# A timed parameter stores its value in 32768ths.
PARAMETER_SCALE = 32768.0

# The state JAudio1's generator starts with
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
