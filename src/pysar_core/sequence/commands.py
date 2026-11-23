"""Represent SEQ commands and their stored argument forms.

Command objects form the editable graph used by bytecode and MML conversion. Branches refer to command objects by
identity. Data preserves bytes that are not represented as commands. Dialects define the platform opcode mappings.
"""

import enum
from dataclasses import dataclass, field

TRACKS = 16

MAX_KEY = 0x7F
MIDDLE_C = 60

FIRST_TRACK = 1 << 0

FULL_VOLUME = 127
PAN_CENTER = 64
PAN_RANGE = 63


class Opcode(enum.IntEnum):
    WAIT = 0x80
    PRG = 0x81
    OPEN_TRACK = 0x88
    JUMP = 0x89
    CALL = 0x8A
    RANDOM = 0xA0
    VARIABLE = 0xA1
    IF = 0xA2
    TIME = 0xA3
    TIME_RANDOM = 0xA4
    TIME_VARIABLE = 0xA5
    TIMEBASE = 0xB0
    ENV_HOLD = 0xB1
    MONOPHONIC = 0xB2
    VELOCITY_RANGE = 0xB3
    BIQUAD_TYPE = 0xB4
    BIQUAD_VALUE = 0xB5
    BANK_SELECT = 0xB6
    MOD_PHASE = 0xBD
    MOD_CURVE = 0xBE
    FRONT_BYPASS = 0xBF
    PAN = 0xC0
    VOLUME = 0xC1
    MAIN_VOLUME = 0xC2
    TRANSPOSE = 0xC3
    PITCH_BEND = 0xC4
    BEND_RANGE = 0xC5
    PRIO = 0xC6
    NOTE_WAIT = 0xC7
    TIE = 0xC8
    PORTA = 0xC9
    MOD_DEPTH = 0xCA
    MOD_SPEED = 0xCB
    MOD_TYPE = 0xCC
    MOD_RANGE = 0xCD
    PORTA_SW = 0xCE
    PORTA_TIME = 0xCF
    ATTACK = 0xD0
    DECAY = 0xD1
    SUSTAIN = 0xD2
    RELEASE = 0xD3
    LOOP_START = 0xD4
    VOLUME2 = 0xD5
    PRINTVAR = 0xD6
    SURROUND_PAN = 0xD7
    LPF_CUTOFF = 0xD8
    FXSEND_A = 0xD9
    FXSEND_B = 0xDA
    MAINSEND = 0xDB
    INIT_PAN = 0xDC
    MUTE = 0xDD
    FXSEND_C = 0xDE
    DAMPER = 0xDF
    MOD_DELAY = 0xE0
    TEMPO = 0xE1
    SWEEP_PITCH = 0xE3
    MOD_PERIOD = 0xE4
    EX_COMMAND = 0xF0
    ENV_RESET = 0xFB
    LOOP_END = 0xFC
    RET = 0xFD
    ALLOC_TRACK = 0xFE
    FIN = 0xFF


class ExOpcode(enum.IntEnum):
    SETVAR = 0x80
    ADDVAR = 0x81
    SUBVAR = 0x82
    MULVAR = 0x83
    DIVVAR = 0x84
    SHIFTVAR = 0x85
    RANDVAR = 0x86
    ANDVAR = 0x87
    ORVAR = 0x88
    XORVAR = 0x89
    NOTVAR = 0x8A
    MODVAR = 0x8B
    CMP_EQ = 0x90
    CMP_GE = 0x91
    CMP_GT = 0x92
    CMP_LE = 0x93
    CMP_LT = 0x94
    CMP_NE = 0x95
    MOD2_CURVE = 0xA0
    MOD2_PHASE = 0xA1
    MOD2_DEPTH = 0xA2
    MOD2_SPEED = 0xA3
    MOD2_TYPE = 0xA4
    MOD2_RANGE = 0xA5
    MOD3_CURVE = 0xA6
    MOD3_PHASE = 0xA7
    MOD3_DEPTH = 0xA8
    MOD3_SPEED = 0xA9
    MOD3_TYPE = 0xAA
    MOD3_RANGE = 0xAB
    MOD4_CURVE = 0xAC
    MOD4_PHASE = 0xAD
    MOD4_DEPTH = 0xAE
    MOD4_SPEED = 0xAF
    MOD4_TYPE = 0xB0
    MOD4_RANGE = 0xB1
    USERPROC = 0xE0
    MOD2_DELAY = 0xE1
    MOD2_PERIOD = 0xE2
    MOD3_DELAY = 0xE3
    MOD3_PERIOD = 0xE4
    MOD4_DELAY = 0xE5
    MOD4_PERIOD = 0xE6


class Encoding(enum.Enum):
    U8 = (0, 0xFF)
    S8 = (-0x80, 0x7F)
    U16 = (0, 0xFFFF)
    S16 = (-0x8000, 0x7FFF)
    VARIABLE_LENGTH = (0, 0x0FFFFFFF)

    def __init__(self, minimum: int, maximum: int) -> None:
        self.minimum = minimum
        self.maximum = maximum


U8_OPCODES = range(0xB0, 0xE0)
S16_OPCODES = range(0xE0, 0xF0)
SIGNED_U8 = frozenset({Opcode.TRANSPOSE, Opcode.PITCH_BEND})

VARIABLE_EX_OPCODES = range(0x80, 0xA0)
U16_EX_OPCODES = range(0xE0, 0xF0)

NEWER_OPCODES = frozenset(
    {Opcode.BANK_SELECT, Opcode.MOD_PHASE, Opcode.MOD_CURVE, Opcode.FRONT_BYPASS, Opcode.MOD_PERIOD}
)
NEWER_EX_OPCODES = frozenset(range(ExOpcode.MOD2_CURVE, ExOpcode.MOD4_RANGE + 1)) | frozenset(
    range(ExOpcode.MOD2_DELAY, ExOpcode.MOD4_PERIOD + 1)
)

COMPARING_EX_OPCODES = range(ExOpcode.CMP_EQ, ExOpcode.CMP_NE + 1)
# Variable commands whose result doesn't depend on the variable's old value.
OVERWRITING_EX_OPCODES = frozenset({ExOpcode.SETVAR, ExOpcode.RANDVAR, ExOpcode.NOTVAR})


class MuteMode(enum.IntEnum):
    OFF = 0
    NO_STOP = 1
    RELEASE = 2
    STOP = 3


SIMPLE_ENCODINGS: dict[int, Encoding] = {
    Opcode.WAIT: Encoding.VARIABLE_LENGTH,
    Opcode.PRG: Encoding.VARIABLE_LENGTH,
    **dict.fromkeys(U8_OPCODES, Encoding.U8),
    **dict.fromkeys(SIGNED_U8, Encoding.S8),
    **dict.fromkeys(S16_OPCODES, Encoding.S16),
}


def encoding_of(opcode: int) -> Encoding | None:
    return SIMPLE_ENCODINGS.get(opcode)


@dataclass(frozen=True, slots=True)
class Random:
    minimum: int
    maximum: int


@dataclass(frozen=True, slots=True)
class Variable:
    number: int


Argument = int | Random | Variable


@dataclass(eq=False, slots=True)
class Command:
    conditional: bool = field(default=False, kw_only=True)


@dataclass(eq=False, slots=True)
class Note(Command):
    key: int = MIDDLE_C
    velocity: int = 127
    length: Argument = 0


@dataclass(eq=False, slots=True)
class Simple(Command):
    opcode: int = Opcode.FIN
    argument: Argument | None = None
    time: Argument | None = None


@dataclass(eq=False, slots=True)
class Jump(Command):
    opcode: int = Opcode.JUMP
    target: Command | None = None


@dataclass(eq=False, slots=True)
class OpenTrack(Command):
    track: int = 1
    target: Command | None = None


@dataclass(eq=False, slots=True)
class AllocTrack(Command):
    tracks: int = FIRST_TRACK


@dataclass(eq=False, slots=True)
class ExCommand(Command):
    opcode: int = ExOpcode.SETVAR
    variable: int | None = None
    argument: Argument | None = None


def ends_flow(command: Command) -> bool:
    if command.conditional:
        return False

    if isinstance(command, Jump):
        return command.opcode == Opcode.JUMP

    return isinstance(command, Simple) and command.opcode in (Opcode.FIN, Opcode.RET)


@dataclass(eq=False, slots=True)
class Data:
    data: bytes = b""
