import struct
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TypeAlias

from pysar_core.errors import FormatError, UnsupportedError

Scalar: TypeAlias = str | int | float | bool


@dataclass(frozen=True, slots=True)
class Expression:
    operation: str
    value: Scalar | None = None
    operands: tuple["Expression", ...] = ()

    def evaluate(self, properties: Mapping[str, Scalar]) -> Scalar:
        memo: dict[int, Scalar] = {}

        def evaluate_expression(expression: Expression) -> Scalar:
            if id(expression) in memo:
                return memo[id(expression)]
            operation = expression.operation
            if operation == "constant":
                if expression.value is None:
                    raise ValueError("A constant condition requires a scalar value.")
                result: Scalar = expression.value
            elif operation == "property":
                name = str(expression.value)
                if name not in properties:
                    raise UnsupportedError(f"Cannot evaluate the condition without property {name!r}.")
                result = properties[name]
            elif operation in ("and", "or"):
                decisive = operation == "or"
                unknown: UnsupportedError | None = None
                result = not decisive
                for operand in expression.operands:
                    try:
                        value = bool(evaluate_expression(operand))
                    except UnsupportedError as error:
                        unknown = error
                        continue
                    if value == decisive:
                        result, unknown = decisive, None
                        break
                if unknown is not None:
                    raise unknown
            elif operation in ("equal", "not_equal"):
                left, right = (evaluate_expression(each) for each in expression.operands)
                result = (left == right) if operation == "equal" else (left != right)
            else:
                raise UnsupportedError(f"Condition operator {operation!r} has no verified evaluation semantics.")

            memo[id(expression)] = result
            return result

        return evaluate_expression(self)


def read_condition(data: bytes) -> Expression:
    if len(data) < 8 or data[:2] != b"C1":
        raise FormatError("Cannot read the Alto condition: its C1 header is missing or truncated.")

    if struct.unpack_from("<H", data, 2)[0] != len(data):
        raise FormatError("The C1 condition size does not match the supplied data.")

    table_offset = data[4]
    if table_offset < 7 + data[5] + data[6] or table_offset % 4:
        raise FormatError("The C1 expression table overlaps its dependencies or is not four-byte aligned.")

    active: set[int] = set()
    memo: dict[int, Expression] = {}

    def read_expression(index: int, depth: int = 0) -> Expression:
        offset = table_offset + index * 4

        if offset + 4 > len(data) or depth > 64:
            raise FormatError("The C1 expression is truncated or exceeds the supported depth of 64.")
        if index in active:
            raise FormatError("The C1 expression references itself through a cycle.")
        if index in memo:
            return memo[index]

        kind, left_index, right_index, _ = data[offset : offset + 4]
        if kind in (8, 9):
            number = struct.unpack_from("<H", data, offset + 2)[0]
            return Expression("property", f"{'%' if kind == 8 else '$'}{number}")

        if kind in (10, 11):
            position = offset + struct.unpack_from("<H", data, offset + 2)[0]
            if position < offset + 4 or position >= len(data):
                raise FormatError("The C1 constant offset points outside its value data.")
            if kind == 11:
                if position + 4 > len(data):
                    raise FormatError("The C1 numeric constant is truncated.")
                return Expression("constant", struct.unpack_from("<f", data, position)[0])
            end = data.find(b"\0", position)

            if end < 0:
                raise FormatError("The C1 string constant has no null terminator.")
            try:
                return Expression("constant", data[position:end].decode("utf-8"))
            except UnicodeDecodeError:
                raise FormatError("The C1 string constant is not valid UTF-8.") from None

        if kind > 7:
            raise UnsupportedError(f"C1 expression opcode {kind} is not supported.")

        active.add(index)
        operands = (
            read_expression(left_index, depth + 1),
            read_expression(right_index, depth + 1),
        )

        active.remove(index)
        operation = {0: "and", 1: "or", 6: "equal", 7: "not_equal"}.get(
            kind, f"opcode_{kind}"
        )

        memo[index] = Expression(operation, operands=operands)
        return memo[index]

    return read_expression(0)
