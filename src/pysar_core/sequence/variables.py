"""Apply SEQ variable arithmetic with the engine's integer rules.

calculate() uses signed 16-bit results and leaves division by zero unchanged. The cast functions reproduce stored
argument widths. divide() and remainder() truncate toward zero instead of using Python's floor-division convention.
"""

import operator
from collections.abc import Callable

from pysar_core.sequence.commands import Encoding, ExOpcode

LOCAL_VARIABLES = range(0, 16)
GLOBAL_VARIABLES = range(16, 32)
TRACK_VARIABLES = range(32, 48)
LOCAL_AND_GLOBAL_VARIABLES = range(LOCAL_VARIABLES.start, GLOBAL_VARIABLES.stop)
VARIABLE_DEFAULT = -1

_U16_MASK = 0xFFFF


def cast(value: int, encoding: Encoding) -> int:
    if encoding is Encoding.U8:
        return value & 0xFF

    if encoding is Encoding.S8:
        return s8(value)

    if encoding is Encoding.U16:
        return value & 0xFFFF

    if encoding is Encoding.S16:
        return s16(value)

    return value


def s8(value: int) -> int:
    return (value + 0x80 & 0xFF) - 0x80


def s16(value: int) -> int:
    return (value + 0x8000 & 0xFFFF) - 0x8000


def s32(value: int) -> int:
    return (value + 0x80000000 & 0xFFFFFFFF) - 0x80000000


def divide(dividend: int, divisor: int) -> int:
    quotient = abs(dividend) // abs(divisor)
    return quotient if (dividend < 0) == (divisor < 0) else -quotient


def remainder(dividend: int, divisor: int) -> int:
    return dividend - divide(dividend, divisor) * divisor


def _shift(value: int, argument: int) -> int:
    return value << argument if argument >= 0 else value >> -argument


COMPARISONS: dict[int, Callable[[int, int], bool]] = {
    ExOpcode.CMP_EQ: operator.eq,
    ExOpcode.CMP_GE: operator.ge,
    ExOpcode.CMP_GT: operator.gt,
    ExOpcode.CMP_LE: operator.le,
    ExOpcode.CMP_LT: operator.lt,
    ExOpcode.CMP_NE: operator.ne,
}

OPERATIONS: dict[int, Callable[[int, int], int]] = {
    ExOpcode.SETVAR: lambda value, argument: argument,
    ExOpcode.ADDVAR: operator.add,
    ExOpcode.SUBVAR: operator.sub,
    ExOpcode.MULVAR: operator.mul,
    ExOpcode.DIVVAR: lambda value, argument: divide(value, argument) if argument else value,
    ExOpcode.MODVAR: lambda value, argument: remainder(value, argument) if argument else value,
    ExOpcode.SHIFTVAR: _shift,
    ExOpcode.ANDVAR: operator.and_,
    ExOpcode.ORVAR: operator.or_,
    ExOpcode.XORVAR: operator.xor,
    ExOpcode.NOTVAR: lambda value, argument: ~(argument & _U16_MASK),
}


def calculate(opcode: int, value: int, argument: int) -> int:
    operation = OPERATIONS.get(opcode)
    return value if operation is None else s16(operation(value, argument))
