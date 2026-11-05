"""Describe JAudio1 instruction layouts and register operations.

The opcode tables feed JaiSeq decoding and MML conversion. Some instructions choose their later operands from flag
bytes or register selectors. The operand functions decode those variable layouts.
"""

import enum

from pysar_core.sequence.jaiseq.dialect import CommandInfo, Flow, Layout, OperandType, Points

_U8 = OperandType.U8
_U16 = OperandType.U16
_U24 = OperandType.U24
_REG = OperandType.REGISTER


class Opcode1(enum.IntEnum):
    PREFIX = 0xB0
    REGISTER_OPCODE = 0xB8
    REG_OP = 0xA9
    REG_TABLE = 0xAA
    OPEN_TRACK = 0xC1
    OPEN_TRACK_BROS = 0xC2
    CALL = 0xC3
    CALL_F = 0xC4
    RET = 0xC5
    RET_F = 0xC6
    JMP = 0xC7
    JMP_F = 0xC8
    LOOP_S = 0xC9
    LOOP_E = 0xCA
    READ_PORT = 0xCB
    WRITE_PORT = 0xCC
    CHECK_PORT_IMPORT = 0xCD
    CHECK_PORT_EXPORT = 0xCE
    WAIT_REG = 0xCF
    CONNECT_NAME = 0xD0
    PARENT_WRITE_PORT = 0xD1
    CHILD_WRITE_PORT = 0xD2
    # The decoder consumes two registers even though the game installs no handler.
    NOP_D3 = 0xD3
    SET_LAST_NOTE = 0xD4
    TIME_RELATE = 0xD5
    SIMPLE_OSC = 0xD6
    SIMPLE_ENV = 0xD7
    SIMPLE_ADSR = 0xD8
    TRANSPOSE = 0xD9
    CLOSE_TRACK = 0xDA
    OUT_SWITCH = 0xDB
    UPDATE_SYNC = 0xDC
    BUS_CONNECT = 0xDD
    PAUSE_STATUS = 0xDE
    SET_INTERRUPT = 0xDF
    DIS_INTERRUPT = 0xE0
    CLR_I = 0xE1
    SET_I = 0xE2
    RET_I = 0xE3
    INT_TIMER = 0xE4
    CONNECT_OPEN = 0xE5
    CONNECT_CLOSE = 0xE6
    SYNC_CPU = 0xE7
    FLUSH_ALL = 0xE8
    FLUSH_RELEASE = 0xE9
    # This wait stores an unsigned 24-bit duration.
    WAIT_3 = 0xEA
    PAN_POW_SET = 0xEB
    IIR_SET = 0xEC
    FIR_SET = 0xED
    EXT_SET = 0xEE
    PAN_SW_SET = 0xEF
    OSC_ROUTE = 0xF0
    IIR_CUT_OFF = 0xF1
    OSC_FULL = 0xF2
    # Pikmin stores one operand here. Luigi's Mansion stores none.
    CHECK_WAVE = 0xFA
    PRINTF = 0xFB
    NOP = 0xFC
    TEMPO = 0xFD
    TIME_BASE = 0xFE
    FINISH = 0xFF


NOTES = range(0x00, 0x80)
WAIT_8 = 0x80
WAIT_16 = 0x88
NOTE_OFFS = range(0x81, 0x90)
RELEASED = 0x08
PARAM = 0x90
REG = 0xA0
FAMILY_MASK = 0xF0
LOW_NIBBLE = 0x0F
TABLE = 0xC0

SOURCES = (_REG, _U8, _U8, _U16)
SOURCE_LETTERS = "rbhw"
TIMES = (None, _REG, _U8, _U16)
TIME_LETTERS = ("", "r", "b", "w")


class RegOperation(enum.IntEnum):
    LOAD = 0
    ADD = 1
    MULTIPLY = 2
    COMPARE = 3


NO_SOURCE = 0x08
SOURCE_BITS = 0x0C
SOURCE_SHIFT = 2
SUBTRACT = 0xAB
INDEXED = 0x80
TABLE_FLAG = 0x40
BASE_REGISTER = 0x20
CONDITION_MASK = 0x0F


def _param(opcode: int) -> tuple[int, CommandInfo]:
    source = opcode >> SOURCE_SHIFT & 3
    time = TIMES[opcode & 3]
    letters = SOURCE_LETTERS[source] + TIME_LETTERS[opcode & 3]
    operands = (_U8, SOURCES[source]) + (() if time is None else (time,))
    return opcode, CommandInfo(f"param_{letters}", operands)


def _reg(opcode: int) -> tuple[int, CommandInfo]:
    if opcode == Opcode1.REG_OP:
        return opcode, CommandInfo("reg_op", layout=Layout.CUSTOM)

    if opcode == Opcode1.REG_TABLE:
        return opcode, CommandInfo("reg_table", layout=Layout.CUSTOM)

    if opcode == SUBTRACT:
        return opcode, CommandInfo("reg_sub_r", (_U8, _REG))

    source = opcode >> SOURCE_SHIFT & 3
    operation = RegOperation(opcode & 3).name.lower()
    name = f"reg_{operation}_{SOURCE_LETTERS[source]}"
    return opcode, CommandInfo(name, (_U8, SOURCES[source]))


def _info(
    opcode: Opcode1,
    *operands: OperandType,
    address: int | None = None,
    points: Points | None = None,
    flow: Flow = Flow.NEXT,
    condition: int | None = None,
    layout: Layout = Layout.OPERANDS,
    second_address: int | None = None,
) -> tuple[int, CommandInfo]:
    name = opcode.name.lower()
    info = CommandInfo(name, operands, address, points, flow, condition, layout, second_address)
    return opcode, info


_CODE = Points.CODE
_DATA = Points.DATA

COMMANDS: dict[int, CommandInfo] = dict(
    [
        *(_param(opcode) for opcode in range(PARAM, PARAM + 0x10)),
        *(_reg(opcode) for opcode in range(REG, REG + 0x10)),
        # The child selector includes flags before the entry-point address.
        _info(Opcode1.OPEN_TRACK, _U8, _U24, address=1, points=_CODE),
        _info(Opcode1.OPEN_TRACK_BROS, _U8, _U24, address=1, points=_CODE),
        _info(Opcode1.CALL, _U24, address=0, points=_CODE),
        # Branch flags select the operand forms that follow the condition.
        _info(Opcode1.CALL_F, flow=Flow.NEXT, condition=0, layout=Layout.CUSTOM),
        _info(Opcode1.RET, flow=Flow.ENDS),
        _info(Opcode1.RET_F, _U8, flow=Flow.ENDS_IF_ALWAYS, condition=0),
        _info(Opcode1.JMP, _U24, address=0, points=_CODE, flow=Flow.ENDS),
        _info(Opcode1.JMP_F, flow=Flow.ENDS_IF_ALWAYS, condition=0, layout=Layout.CUSTOM),
        # Zero loop count repeats forever.
        _info(Opcode1.LOOP_S, _U16),
        _info(Opcode1.LOOP_E),
        # A port index is followed by the destination register.
        _info(Opcode1.READ_PORT, _U8, _U8),
        # A port index is followed by the value to write.
        _info(Opcode1.WRITE_PORT, _U8, _REG),
        _info(Opcode1.CHECK_PORT_IMPORT, _U8),
        _info(Opcode1.CHECK_PORT_EXPORT, _U8),
        # The wait duration is measured in sequence ticks.
        _info(Opcode1.WAIT_REG, _REG),
        _info(Opcode1.CONNECT_NAME, _U16, _U16),
        _info(Opcode1.PARENT_WRITE_PORT, _U8, _REG),
        # The first byte packs the child index and port into separate nibbles.
        _info(Opcode1.CHILD_WRITE_PORT, _U8, _REG),
        _info(Opcode1.NOP_D3, _REG, _REG),
        _info(Opcode1.SET_LAST_NOTE, _U8),
        _info(Opcode1.TIME_RELATE, _U8),
        _info(Opcode1.SIMPLE_OSC, _U8),
        # Zero selects the attack table. One selects the release table.
        _info(Opcode1.SIMPLE_ENV, _U8, _U24, address=1, points=_DATA),
        # ADSR values are followed by the release duration.
        _info(Opcode1.SIMPLE_ADSR, _U16, _U16, _U16, _U16, _U16),
        _info(Opcode1.TRANSPOSE, _U8),
        _info(Opcode1.CLOSE_TRACK, _U8),
        _info(Opcode1.OUT_SWITCH, _U8),
        _info(Opcode1.UPDATE_SYNC, _U16),
        # The bus index precedes its mix level.
        _info(Opcode1.BUS_CONNECT, _U8, _U16),
        _info(Opcode1.PAUSE_STATUS, _U8),
        # An interrupt index precedes its handler address.
        _info(Opcode1.SET_INTERRUPT, _U8, _U24, address=1, points=_CODE),
        _info(Opcode1.DIS_INTERRUPT, _U8),
        _info(Opcode1.CLR_I),
        _info(Opcode1.SET_I),
        _info(Opcode1.RET_I, flow=Flow.ENDS),
        # Interrupt timers store a repeat count followed by a tick interval.
        _info(Opcode1.INT_TIMER, _U8, _U16),
        _info(Opcode1.CONNECT_OPEN),
        _info(Opcode1.CONNECT_CLOSE),
        _info(Opcode1.SYNC_CPU, _U16),
        _info(Opcode1.FLUSH_ALL),
        _info(Opcode1.FLUSH_RELEASE),
        _info(Opcode1.WAIT_3, _U24),
        _info(Opcode1.PAN_POW_SET, _U8, _U8, _U8, _U8, _U8),
        _info(Opcode1.IIR_SET, _U16, _U16, _U16, _U16),
        _info(Opcode1.FIR_SET, _U24, address=0, points=_DATA),
        # The game writes 0x40 bytes at this address. Preserve the whole buffer as data.
        _info(Opcode1.EXT_SET, _U24, address=0, points=_DATA),
        _info(Opcode1.PAN_SW_SET, _U8, _U8, _U8),
        _info(Opcode1.OSC_ROUTE, _U8),
        _info(Opcode1.IIR_CUT_OFF, _U8),
        # Flags select the attack and release envelope addresses that follow.
        _info(Opcode1.OSC_FULL, _U8, _U24, _U24, address=1, points=_DATA, second_address=2),
        _info(Opcode1.CHECK_WAVE),
        _info(Opcode1.PRINTF, layout=Layout.TEXT),
        _info(Opcode1.NOP),
        _info(Opcode1.TEMPO, _U16),
        _info(Opcode1.TIME_BASE, _U16),
        _info(Opcode1.FINISH, flow=Flow.ENDS),
    ]
)


def branch_operands(flags: int) -> tuple[OperandType, ...]:
    if not flags & INDEXED:
        return (_U24,)

    if not flags & TABLE_FLAG:
        return (_REG,)

    return (_REG, _REG if flags & BASE_REGISTER else _U24)


def reg_op_operands(selector: int) -> tuple[OperandType, ...]:
    source = selector & SOURCE_BITS
    if source == NO_SOURCE:
        return ()

    return (SOURCES[source >> SOURCE_SHIFT],)


def reg_table_operands(selector: int) -> tuple[OperandType, ...]:
    return (_REG, SOURCES[(selector & SOURCE_BITS) >> SOURCE_SHIFT])
