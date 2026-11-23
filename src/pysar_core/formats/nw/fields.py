"""Encode NintendoWare typed references and offset tables.

These binary field factories translate stored offsets to referenced objects. Format records use them inside Struct
annotations. Table factories expose list annotations while retaining their on-disk reference layout.
"""

import struct
from types import UnionType
from typing import Annotated, Any, TypeVar, Union, get_args, get_origin

from pysar_core.binary import Slot, compile_struct
from pysar_core.binary.structs import Kind, ReadContext, StructKind, Wrapper, WriteContext, add_to_path, kind_of
from pysar_core.errors import FormatError, PysarCoreError, WriteError
from pysar_core.formats.nw.common import (
    NULL_OFFSET,
    NULL_TYPE,
    OPTION_SIZE,
    REFERENCE_FORMAT,
    TABLE_COUNT_SIZE,
    U32_SIZE,
    read_bit_flags,
    write_bit_flags,
)

T = TypeVar("T")

REFERENCE_SIZE = struct.calcsize("<" + REFERENCE_FORMAT)
WORD_ALIGNMENT = U32_SIZE


class _References:
    def __init__(self, choices: list[Any], null_type: int) -> None:
        self.targets = {choice.TYPE: kind_of(choice) for choice in choices}
        self.null_type = null_type

    def read(self, context: ReadContext, values: tuple[Any, ...], base: int) -> Any:
        type_id, offset = values
        if offset == NULL_OFFSET:
            return None

        kind = self.targets.get(type_id)
        if kind is None:
            raise FormatError(f"a reference has the unknown type 0x{type_id:04X}", code="bad-value")

        return context.read(kind, base + offset)

    def write(self, context: WriteContext, value: Any, slot: Slot, base: int) -> tuple[Any, ...]:
        if value is None:
            return self.null_type, NULL_OFFSET

        type_id, kind = self._target_of(value)

        def point_at(target: int) -> None:
            context.writer.fill(slot, type_id, target - base)

        context.write_later(kind, value, point_at)
        return type_id, NULL_OFFSET

    def _target_of(self, value: Any) -> tuple[int, Kind]:
        for type_id, kind in self.targets.items():
            if not isinstance(kind, StructKind) or isinstance(value, kind.cls):
                return type_id, kind

        raise WriteError(f"a reference can't point at {type(value).__name__}")


class _RefKind(Kind):
    def __init__(self, references: _References, *, optional: bool) -> None:
        self.references = references
        self.optional = optional

    @property
    def alignment(self) -> int:
        return WORD_ALIGNMENT

    @property
    def format(self) -> str:
        return REFERENCE_FORMAT

    @property
    def value_count(self) -> int:
        return 2

    def decode(self, context: ReadContext, values: tuple[Any, ...], offset: int) -> Any:
        value = self.references.read(context, values, context.struct_start)
        if value is None and not self.optional:
            raise FormatError("a required reference is null", offset=offset, code="bad-offset")

        return value

    def encode(self, context: WriteContext, value: Any, offset: int) -> tuple[Any, ...]:
        if value is None and not self.optional:
            raise WriteError("a required reference has no value")

        slot = Slot(offset, REFERENCE_FORMAT)
        return self.references.write(context, value, slot, context.struct_start)


class _RefWrapper(Wrapper):
    def __init__(self, *, optional: bool) -> None:
        self.optional = optional

    def wrap(self, inner: Any) -> Kind:
        references = _References(_choices(inner), NULL_TYPE)
        return _RefKind(references, optional=self.optional)


Ref = Annotated[T, _RefWrapper(optional=False)]
OptionalRef = Annotated[T | None, _RefWrapper(optional=True)]


class _RefTableKind(Kind):
    def __init__(self, references: _References, *, optional: bool) -> None:
        self.references = references
        self.optional = optional

    @property
    def alignment(self) -> int:
        return WORD_ALIGNMENT

    def read(self, context: ReadContext, offset: int) -> tuple[Any, int]:
        reader = context.reader
        count = reader.u32_at(offset)
        first = offset + TABLE_COUNT_SIZE
        records = reader.unpack_records_at(first, REFERENCE_FORMAT, count)

        items = []
        for index, values in enumerate(records):
            try:
                item = self.references.read(context, values, offset)
                if item is None and not self.optional:
                    position = first + index * REFERENCE_SIZE
                    raise FormatError("a table holds a null reference", offset=position, code="bad-offset")
            except PysarCoreError as error:
                add_to_path(error, index)
                raise

            items.append(item)

        return items, first + count * REFERENCE_SIZE

    def write(self, context: WriteContext, value: Any) -> None:
        writer = context.writer
        table = writer.pos
        writer.u32(len(value))
        for index, item in enumerate(value):
            context.steps.append(index)
            if item is None and not self.optional:
                raise WriteError("a table can't hold None")

            slot = Slot(writer.pos, REFERENCE_FORMAT)
            values = self.references.write(context, item, slot, table)
            writer.pack(REFERENCE_FORMAT, *values)
            context.steps.pop()


class _RefTableWrapper(Wrapper):
    def __init__(self, *, null_type: int = NULL_TYPE) -> None:
        self.null_type = null_type

    def wrap(self, inner: Any) -> Kind:
        # The field factory keeps RefTable[X] compatible with list[X] annotations.
        (item,) = get_args(inner)
        choices = _choices(item)
        optional = type(None) in _union_args(item)
        return _RefTableKind(_References(choices, self.null_type), optional=optional)


class _TableKind(Kind):
    def __init__(self, item: Kind) -> None:
        self.item = item

    @property
    def alignment(self) -> int:
        return WORD_ALIGNMENT

    def read(self, context: ReadContext, offset: int) -> tuple[Any, int]:
        item_format = self.item.format
        if item_format is None:
            raise TypeError("tables can only hold values of a fixed size")

        reader = context.reader
        count = reader.u32_at(offset)
        size = compile_struct(reader.byte_order, item_format).size
        first = offset + TABLE_COUNT_SIZE
        records = reader.unpack_records_at(first, item_format, count)

        items = []
        for index, values in enumerate(records):
            try:
                items.append(self.item.decode(context, values, first + index * size))
            except PysarCoreError as error:
                add_to_path(error, index)
                raise

        return items, first + count * size

    def write(self, context: WriteContext, value: Any) -> None:
        context.writer.u32(len(value))
        for index, item in enumerate(value):
            context.steps.append(index)
            context.write_inline(self.item, item)
            context.steps.pop()


class _TableWrapper(Wrapper):
    def wrap(self, inner: Any) -> Kind:
        # The field factory keeps Table[X] compatible with list[X] annotations.
        (item,) = get_args(inner)
        return _TableKind(kind_of(item))


RefTable = Annotated[list[T], _RefTableWrapper()]
Table = Annotated[list[T], _TableWrapper()]


def ref_table(null_type: int) -> _RefTableWrapper:
    return _RefTableWrapper(null_type=null_type)


class _OptionsKind(Kind):
    @property
    def alignment(self) -> int:
        return OPTION_SIZE

    def read(self, context: ReadContext, offset: int) -> tuple[Any, int]:
        values = read_bit_flags(context.reader, offset)
        return values, offset + OPTION_SIZE * (1 + len(values))

    def write(self, context: WriteContext, value: Any) -> None:
        write_bit_flags(context.writer, value)


Options = Annotated[dict[int, int], _OptionsKind()]


def _union_args(inner: Any) -> list[Any]:
    if get_origin(inner) in (Union, UnionType):
        return list(get_args(inner))

    return [inner]


def _choices(inner: Any) -> list[Any]:
    return [arg for arg in _union_args(inner) if arg is not type(None)]
