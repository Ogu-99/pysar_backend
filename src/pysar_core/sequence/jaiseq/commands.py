"""Represent JaiSeq instructions and referenced data.

Instruction operands can contain registers or references to other items. The bytecode layer resolves stored addresses
into those references. JAudio1 and JAudio2 share these records but use separate opcode tables.
"""

import enum
from dataclasses import dataclass, field

from pysar_core.sequence.commands import MIDDLE_C, Command, Data

MAX_KEY = 0x7F
VOICE_MASK = 0x07
GATE_VOICE = 0
VOICES = 8
SWEEP = 0x80
TIE = 0x40

NOTE_OFF_ALIAS = 0x08

FULL_VELOCITY = 0x7F


class Opcode(enum.IntEnum):
    EXTENDED = 0xB0
    NOTE_ON = 0xB1
    NOTE_OFF = 0xB2
    NOTE = 0xB3
    SET_LAST_NOTE = 0xB4
    PARAM_E = 0xB8
    PARAM_I = 0xB9
    PARAM_EI = 0xBA
    PARAM_II = 0xBB
    OPEN_TRACK = 0xC1
    CLOSE_TRACK = 0xC2
    CALL = 0xC3
    CALL_F = 0xC4
    RET = 0xC5
    RET_F = 0xC6
    JMP = 0xC7
    JMP_F = 0xC8
    JMP_TABLE = 0xC9
    CALL_TABLE = 0xCA
    LOOP_S = 0xCB
    LOOP_E = 0xCC
    READ_PORT = 0xD0
    WRITE_PORT = 0xD1
    CHECK_PORT_IMPORT = 0xD2
    CHECK_PORT_EXPORT = 0xD3
    PARENT_WRITE_PORT = 0xD4
    CHILD_WRITE_PORT = 0xD5
    PARENT_READ_PORT = 0xD6
    CHILD_READ_PORT = 0xD7
    REG_LOAD = 0xD8
    REG = 0xD9
    REG_I = 0xDA
    REG_UNI = 0xDB
    REG_TBL_LOAD = 0xDC
    TEMPO = 0xE0
    BANK_PRG = 0xE1
    BANK = 0xE2
    PRG = 0xE3
    ENV_SCALE_SET = 0xE7
    ENV_SET = 0xE8
    SIMPLE_ADSR = 0xE9
    BUS_CONNECT = 0xEA
    IIR_CUT_OFF = 0xEB
    IIR_SET = 0xEC
    FIR_SET = 0xED
    WAIT = 0xF0
    WAIT_BYTE = 0xF1
    SET_INT_TABLE = 0xF3
    SET_INTERRUPT = 0xF4
    DIS_INTERRUPT = 0xF5
    RET_I = 0xF6
    CLR_I = 0xF7
    INT_TIMER = 0xF8
    SYNC_CPU = 0xF9
    PRINTF = 0xFD
    NOP = 0xFE
    FINISH = 0xFF


class ExtendedOpcode(enum.IntEnum):
    DUMP = 0x01


class Condition(enum.IntEnum):
    ALWAYS = 0
    ZERO = 1
    NOT_ZERO = 2
    ONE = 3
    NEGATIVE = 4
    NOT_NEGATIVE = 5


@dataclass(frozen=True, slots=True)
class Register:
    number: int


@dataclass(eq=False, slots=True)
class JumpTable:
    targets: list[Command] = field(default_factory=list)


Item = Command | Data | JumpTable
Operand = int | Register | Item


@dataclass(eq=False, slots=True)
class Note(Command):
    key: int = MIDDLE_C
    flags: int = GATE_VOICE
    velocity: int = FULL_VELOCITY
    length: int | None = 0
    length_size: int | None = None
    gate: int | None = None

    @property
    def voice(self) -> int:
        return self.flags & VOICE_MASK


@dataclass(eq=False, slots=True)
class NoteOff(Command):
    voice: int = 1
    alias: bool = False
    release: int | None = None


@dataclass(eq=False, slots=True)
class Instruction(Command):
    opcode: int = Opcode.NOP
    operands: tuple[Operand, ...] = ()
    prefix: bytes | None = None


@dataclass(eq=False, slots=True)
class Wait(Command):
    ticks: int = 0
    ticks_size: int | None = None
    prefix: bytes | None = None


@dataclass(eq=False, slots=True)
class Printf(Command):
    text: bytes = b""
    values: tuple[int, ...] = ()
    prefix: bytes | None = None


@dataclass(eq=False, slots=True)
class Extended(Command):
    opcode: int = ExtendedOpcode.DUMP
    prefix: bytes | None = None
