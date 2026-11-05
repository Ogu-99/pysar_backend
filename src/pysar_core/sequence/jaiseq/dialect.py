"""Describe JaiSeq operand layouts and JAudio2 opcodes.

JaiDialect describes each instruction for bytecode and MML conversion. JAUDIO2 supplies the standard JAudio2 table.
JAudio1 dialects reuse these records with their own command tables and operand layouts.
"""

import enum
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pysar_core.sequence.jaiseq.commands import ExtendedOpcode, Opcode

if TYPE_CHECKING:
    from pysar_core.sequence.jaiseq.stored import CommandWriter, Found


class OperandType(enum.IntEnum):
    U8 = 0
    U16 = 1
    U24 = 2
    REGISTER = 3

    @property
    def size(self) -> int:
        return _SIZES[self]


_SIZES = {OperandType.U8: 1, OperandType.U16: 2, OperandType.U24: 3, OperandType.REGISTER: 1}


class Points(enum.Enum):
    CODE = enum.auto()
    JUMP_TABLE = enum.auto()
    DATA = enum.auto()


class Flow(enum.Enum):
    NEXT = enum.auto()
    ENDS = enum.auto()
    ENDS_IF_ALWAYS = enum.auto()


class Layout(enum.Enum):
    OPERANDS = enum.auto()
    VARIABLE_LENGTH = enum.auto()
    TEXT = enum.auto()
    EXTENDED = enum.auto()
    CUSTOM = enum.auto()


@dataclass(frozen=True, slots=True)
class CommandInfo:
    name: str
    operands: tuple[OperandType, ...] = ()
    address: int | None = None
    points: Points | None = None
    flow: Flow = Flow.NEXT
    condition: int | None = None
    layout: Layout = Layout.OPERANDS
    second_address: int | None = None
    entries: int | None = None
    jumps: bool = True

    @property
    def addresses(self) -> tuple[int, ...]:
        both = (self.address, self.second_address)
        return tuple(index for index in both if index is not None)


@dataclass(frozen=True, slots=True)
class JaiDialect:
    name: str
    notes: range
    note_offs: range
    prefixes: range
    first_opcode: int
    commands: Mapping[int, CommandInfo]
    extended: Mapping[int, str]
    extended_count: int
    variable_length_bytes: int
    call_stack_depth: int
    printf_buffer: int
    condition_mask: int = 0xFF
    generation: int = 2
    reader: "Callable[[memoryview, int, JaiDialect], Found] | None" = None
    writer: "type[CommandWriter] | None" = None

    def info(self, opcode: int) -> CommandInfo:
        info = self.commands.get(opcode)
        if info is None:
            return CommandInfo(f"op_{opcode:02x}")

        return info


def _info(
    opcode: Opcode,
    *operands: OperandType,
    address: int | None = None,
    points: Points | None = None,
    flow: Flow = Flow.NEXT,
    condition: int | None = None,
    layout: Layout = Layout.OPERANDS,
) -> tuple[int, CommandInfo]:
    name = opcode.name.lower()
    info = CommandInfo(name, operands, address, points, flow, condition, layout)
    return opcode, info


INTERRUPT_KINDS = 7

_U8 = OperandType.U8
_U16 = OperandType.U16
_U24 = OperandType.U24
_REG = OperandType.REGISTER


_JAUDIO2_COMMANDS = dict(
    [
        _info(Opcode.EXTENDED, layout=Layout.EXTENDED),
        # Note operands: key then voice then velocity.
        _info(Opcode.NOTE_ON, _U8, _U8, _U8),
        # This operand selects the voice to release.
        _info(Opcode.NOTE_OFF, _U8),
        # Gate-note operands: flags then key then velocity then length.
        _info(Opcode.NOTE, _U8, _U8, _U8, _U16),
        _info(Opcode.SET_LAST_NOTE, _U8),
        # The parameter index precedes its value.
        _info(Opcode.PARAM_E, _U8, _U8),
        _info(Opcode.PARAM_I, _U8, _U16),
        # Ramped parameters add a tick count after the value.
        _info(Opcode.PARAM_EI, _U8, _U8, _U16),
        _info(Opcode.PARAM_II, _U8, _U16, _U16),
        # The child index precedes the entry-point address.
        _info(Opcode.OPEN_TRACK, _U8, _U24, address=1, points=Points.CODE),
        _info(Opcode.CLOSE_TRACK, _U8),
        _info(Opcode.CALL, _U24, address=0, points=Points.CODE),
        # Conditional branches store the condition before the target address.
        _info(Opcode.CALL_F, _U8, _U24, address=1, points=Points.CODE),
        _info(Opcode.RET, flow=Flow.ENDS),
        _info(Opcode.RET_F, _U8, flow=Flow.ENDS_IF_ALWAYS, condition=0),
        _info(Opcode.JMP, _U24, address=0, points=Points.CODE, flow=Flow.ENDS),
        _info(Opcode.JMP_F, _U8, _U24, address=1, points=Points.CODE, flow=Flow.ENDS_IF_ALWAYS, condition=0),
        # The table index precedes the table address.
        _info(Opcode.JMP_TABLE, _REG, _U24, address=1, points=Points.JUMP_TABLE, flow=Flow.ENDS),
        _info(Opcode.CALL_TABLE, _REG, _U24, address=1, points=Points.JUMP_TABLE),
        # Zero loop count repeats forever.
        _info(Opcode.LOOP_S, _U16),
        _info(Opcode.LOOP_E),
        # A port index is followed by the destination register.
        _info(Opcode.READ_PORT, _U8, _U8),
        # A port index is followed by the value to write.
        _info(Opcode.WRITE_PORT, _U8, _REG),
        _info(Opcode.CHECK_PORT_IMPORT, _U8),
        _info(Opcode.CHECK_PORT_EXPORT, _U8),
        _info(Opcode.PARENT_WRITE_PORT, _U8, _REG),
        # The first byte packs the child index and port into separate nibbles.
        _info(Opcode.CHILD_WRITE_PORT, _U8, _REG),
        _info(Opcode.PARENT_READ_PORT, _U8, _U8),
        _info(Opcode.CHILD_READ_PORT, _U8, _U8),
        # The destination register precedes its new value.
        _info(Opcode.REG_LOAD, _U8, _U16),
        # Register arithmetic stores the operation before the destination and value.
        _info(Opcode.REG, _U8, _U8, _REG),
        _info(Opcode.REG_I, _U8, _U8, _U16),
        _info(Opcode.REG_UNI, _U8, _U8),
        # Table operations store the operation before the destination and table address. The index follows.
        _info(Opcode.REG_TBL_LOAD, _U8, _U8, _U24, _REG, address=2, points=Points.DATA),
        _info(Opcode.TEMPO, _U16),
        _info(Opcode.BANK_PRG, _U16),
        _info(Opcode.BANK, _U8),
        _info(Opcode.PRG, _U8),
        # The oscillator index precedes its scale.
        _info(Opcode.ENV_SCALE_SET, _U8, _U16),
        # The oscillator index precedes its envelope address.
        _info(Opcode.ENV_SET, _U8, _U24, address=1, points=Points.DATA),
        # Envelope stages are attack then hold then decay then sustain then release.
        _info(Opcode.SIMPLE_ADSR, _U16, _U16, _U16, _U16, _U16),
        # The bus index precedes its mix level.
        _info(Opcode.BUS_CONNECT, _U8, _U16),
        _info(Opcode.IIR_CUT_OFF, _U8),
        _info(Opcode.IIR_SET, _U16, _U16, _U16, _U16),
        _info(Opcode.FIR_SET, _U24, address=0, points=Points.DATA),
        _info(Opcode.WAIT, layout=Layout.VARIABLE_LENGTH),
        _info(Opcode.WAIT_BYTE, _U8),
        (
            Opcode.SET_INT_TABLE,
            CommandInfo(
                Opcode.SET_INT_TABLE.name.lower(),
                (_U24,),
                address=0,
                points=Points.JUMP_TABLE,
                entries=INTERRUPT_KINDS,
                jumps=False,
            ),
        ),
        _info(Opcode.SET_INTERRUPT, _U16),
        _info(Opcode.DIS_INTERRUPT, _U16),
        _info(Opcode.RET_I, flow=Flow.ENDS),
        _info(Opcode.CLR_I),
        # Interrupt timers store a repeat count followed by a tick interval.
        _info(Opcode.INT_TIMER, _U8, _U16),
        _info(Opcode.SYNC_CPU, _U16),
        _info(Opcode.PRINTF, layout=Layout.TEXT),
        _info(Opcode.NOP),
        _info(Opcode.FINISH, flow=Flow.ENDS),
    ]
)

JAUDIO2 = JaiDialect(
    name="JAudio2",
    notes=range(0x00, 0x80),
    note_offs=range(0x80, 0x90),
    prefixes=range(0x90, 0xA0),
    first_opcode=0xA0,
    commands=_JAUDIO2_COMMANDS,
    extended={ExtendedOpcode.DUMP: "dump"},
    extended_count=0xFF,
    variable_length_bytes=4,
    call_stack_depth=8,
    printf_buffer=128,
)
