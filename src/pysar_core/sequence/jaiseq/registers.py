import enum

REGISTERS = 14
BYTE_REGISTERS = 3
FLAG = 3

U8 = 0xFF
U16 = 0xFFFF
U32 = 0xFFFFFFFF
BYTE = 8

RANDOM_MULTIPLIER = 0x0019660D
RANDOM_INCREMENT = 0x3C6EF35F
RANDOM_SHIFT = 9


class Pair(enum.IntEnum):
    # A and B as one 16-bit value with A being the high byte
    AB = 32
    # X and Y as one 32-bit value with X being the upper half
    XY = 33
    X_HIGH = 34
    X_LOW = 35
    Y_HIGH = 36
    Y_LOW = 37
    # Registers 6 and 7, 8 and 9, 10 and 11, 12 and 13, 32 bits each
    R6 = 38
    R8 = 39
    R10 = 40
    R12 = 41


class SpecialRegister(enum.IntEnum):
    PORTS = 0x40
    CHILDREN = 0x60
    LOOP_COUNT = 0x61
    # The timebase set by only the first track
    TIMEBASE = 0x62
    TRANSPOSE = 0x63
    BEND_SENSE = 0x64
    GATE_RATE = 0x65
    SKIP_SAMPLES = 0x66
    BANK = 0x67
    PROGRAM = 0x68
    PAN_POWER = 0x69
    # The release priority in the upper byte, the note-on priority in the lower byte
    PRIORITIES = 0x6A
    NOTE_ON_PRIORITY = 0x6B
    RELEASE_PRIORITY = 0x6C
    DIRECT_RELEASE = 0x6D
    # The depth of the vibrato in 1524ths of an octave, or 12192ths
    VIBRATO_DEPTH = 0x6E
    VIBRATO_DEPTH_FINE = 0x6F
    # The depth of the tremolo in 256ths, and the rates in 64ths
    TREMOLO_DEPTH = 0x70
    VIBRATO_RATE = 0x71
    TREMOLO_RATE = 0x72
    # The delays of the LFOs in sub-frames
    VIBRATO_DELAY = 0x73
    TREMOLO_DELAY = 0x74


PORT_REGISTERS = range(SpecialRegister.PORTS, SpecialRegister.PORTS + 16)


class Operation(enum.IntEnum):
    LOAD = 0
    ADD = 1
    SUBTRACT = 2
    COMPARE = 3
    MULTIPLY = 4
    AND = 5
    OR = 6
    XOR = 7
    RANDOM = 8
    SHIFT_LEFT = 9
    SHIFT_RIGHT = 10
    NEGATE = 11
    LOAD_U8 = 12
    LOAD_U16 = 13
    LOAD_U24 = 14
    LOAD_U32 = 15
    LOAD_U32_AT = 16


class Registers:
    __slots__ = ("values",)

    def __init__(self) -> None:
        self.values = [0] * REGISTERS


class JaiRandom:
    def __init__(self, seed: int = 0) -> None:
        self.state = seed & U32

    def next(self) -> int:
        self.state = (self.state * RANDOM_MULTIPLIER + RANDOM_INCREMENT) & U32
        return self.state >> RANDOM_SHIFT
