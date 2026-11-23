"""Encode Wii sound references and offset-based tables.

Format records use these binary field factories to read and write relative references. The active base and version
control how offsets are interpreted. Table annotations expose ordinary Python lists.
"""

import struct
from types import UnionType
from typing import Annotated, Any, TypeVar, Union, get_args, get_origin

from pysar_core.binary import BinaryWriter, Slot
from pysar_core.binary.structs import Kind, ReadContext, StructKind, Wrapper, WriteContext, add_to_path, kind_of
from pysar_core.errors import FormatError, PysarCoreError, UnsupportedError, WriteError
from pysar_core.formats.nw4r.references import REF_FORMAT, REF_OFFSET, DataRef

T = TypeVar("T")

REF_ALIGNMENT = 4

WORD_SIZE = 4

TYPED_OFFSET_FORMAT = "BBH"
MAX_TYPED_OFFSET = 0xFFFF

NO_TYPED_OFFSET = (0, 0, 0)


class _DataRefKind(Kind):
    def __init__(self, targets: dict[int, Kind], *, optional: bool, local: bool) -> None:
        self.targets = targets
        self.optional = optional
        self.local = local

    @property
    def alignment(self) -> int:
        return WORD_SIZE

    @property
    def format(self) -> str:
        return REF_FORMAT

    @property
    def value_count(self) -> int:
        return 3

    def decode(self, context: ReadContext, values: tuple[Any, ...], offset: int) -> Any:
        ref = DataRef(*values)
        if ref.is_null:
            if self.optional:
                return None

            raise FormatError("a required reference is null", offset=offset, code="bad-offset")

        base = context.struct_start if self.local else context.required_base
        target = ref.resolve(base, source_offset=offset)
        assert target is not None
        kind = self.targets.get(ref.data_type)
        if kind is None:
            raise FormatError(f"unknown data type {ref.data_type}", offset=offset, code="bad-value")

        return context.read(kind, target)

    def encode(self, context: WriteContext, value: Any, offset: int) -> tuple[Any, ...]:
        if value is None:
            if not self.optional:
                raise WriteError("a required reference has no value")

            return 0, 0, 0

        data_type, kind = _target_of(self.targets, value)
        base = context.struct_start if self.local else context.required_base

        def point_at(target: int) -> None:
            fill_data_ref(context.writer, offset, data_type, target - base)

        context.write_later(kind, value, point_at, REF_ALIGNMENT)
        return 0, 0, 0


class _RefWrapper(Wrapper):
    def __init__(self, *, optional: bool, local: bool = False) -> None:
        self.optional = optional
        self.local = local

    def wrap(self, inner: Any) -> Kind:
        choices = _choices(inner)
        if len(choices) == 1:
            return _DataRefKind({0: kind_of(choices[0])}, optional=self.optional, local=self.local)

        targets = _targets(choices)
        return _DataRefKind(targets, optional=self.optional, local=self.local)


class _OffsetKind(Kind):
    def __init__(self, target: Kind, *, optional: bool) -> None:
        self.target = target
        self.optional = optional

    @property
    def alignment(self) -> int:
        return WORD_SIZE

    @property
    def format(self) -> str:
        return "I"

    def decode(self, context: ReadContext, values: tuple[Any, ...], offset: int) -> Any:
        (relative,) = values
        if relative == 0:
            if self.optional:
                return None

            raise FormatError("a required offset is 0", offset=offset, code="bad-offset")

        return context.read(self.target, context.required_base + relative)

    def encode(self, context: WriteContext, value: Any, offset: int) -> tuple[Any, ...]:
        if value is None:
            if not self.optional:
                raise WriteError("a required offset has no value")

            return (0,)

        base = context.required_base

        def point_at(target: int) -> None:
            context.writer.fill(Slot(offset, "I"), target - base)

        context.write_later(self.target, value, point_at, REF_ALIGNMENT)
        return (0,)


class _OffsetWrapper(Wrapper):
    def __init__(self, *, optional: bool) -> None:
        self.optional = optional

    def wrap(self, inner: Any) -> Kind:
        if self.optional:
            choices = _choices(inner)
            if len(choices) != 1:
                raise TypeError("an untyped offset must have exactly one target type")

            (inner,) = choices

        return _OffsetKind(kind_of(inner), optional=self.optional)


class _TypedOffsetKind(Kind):
    def __init__(self, targets: dict[int, Kind], *, optional: bool) -> None:
        self.targets = targets
        self.optional = optional

    @property
    def alignment(self) -> int:
        return WORD_SIZE

    @property
    def format(self) -> str:
        return TYPED_OFFSET_FORMAT

    @property
    def value_count(self) -> int:
        return 3

    def decode(self, context: ReadContext, values: tuple[Any, ...], offset: int) -> Any:
        data_type, middle, relative = values
        if middle:
            raise UnsupportedError(
                f"a typed offset has {middle} in its second byte, not 0", offset=offset, code="bad-value"
            )

        if self.optional and values == NO_TYPED_OFFSET:
            return None

        kind = self.targets.get(data_type)
        if kind is None:
            raise FormatError(f"unknown data type {data_type}", offset=offset, code="bad-value")

        return context.read(kind, context.required_base + relative)

    def encode(self, context: WriteContext, value: Any, offset: int) -> tuple[Any, ...]:
        if value is None:
            if not self.optional:
                raise WriteError("a required typed offset has no value")

            return NO_TYPED_OFFSET

        data_type, kind = _target_of(self.targets, value)
        base = context.required_base
        slot = Slot(offset, TYPED_OFFSET_FORMAT)

        def point_at(target: int) -> None:
            fill_typed_offset(context.writer, slot, data_type, target - base)

        context.write_later(kind, value, point_at)
        return NO_TYPED_OFFSET


class _TypedOffsetWrapper(Wrapper):
    def __init__(self, *, optional: bool) -> None:
        self.optional = optional

    def wrap(self, inner: Any) -> Kind:
        return _TypedOffsetKind(_targets(_choices(inner)), optional=self.optional)


def fill_data_ref(writer: BinaryWriter, offset: int, data_type: int, relative: int) -> None:
    writer.fill(Slot(offset, REF_FORMAT), REF_OFFSET, data_type, relative)


def fill_typed_offset(writer: BinaryWriter, slot: Slot, data_type: int, offset: int) -> None:
    if offset > MAX_TYPED_OFFSET:
        raise WriteError(f"offsets beyond 0x{MAX_TYPED_OFFSET:X} can't be written, got 0x{offset:X}")

    writer.fill(slot, data_type, 0, offset)


def _choices(inner: Any) -> list[Any]:
    if get_origin(inner) in (Union, UnionType):
        return [arg for arg in get_args(inner) if arg is not type(None)]

    return [inner]


def _targets(choices: list[Any]) -> dict[int, Kind]:
    targets: dict[int, Kind] = {}
    for choice in choices:
        data_type = getattr(choice, "DATA_TYPE", None)
        if not isinstance(data_type, int) or not 0 <= data_type <= 0xFF:
            raise TypeError(f"reference type {choice!r} needs a DATA_TYPE between 0 and 255")

        if data_type in targets:
            raise TypeError(f"reference targets share DATA_TYPE {data_type}")

        targets[data_type] = kind_of(choice)

    return targets


def _target_of(targets: dict[int, Kind], value: Any) -> tuple[int, Kind]:
    if len(targets) == 1:
        return next(iter(targets.items()))

    for data_type, kind in targets.items():
        if isinstance(kind, StructKind) and isinstance(value, kind.cls):
            return data_type, kind

    raise WriteError(f"a reference can't point at {type(value).__name__}")


Ref = Annotated[T, _RefWrapper(optional=False)]
OptionalRef = Annotated[T | None, _RefWrapper(optional=True)]
OptionalLocalRef = Annotated[T | None, _RefWrapper(optional=True, local=True)]
Offset = Annotated[T, _OffsetWrapper(optional=False)]
OptionalOffset = Annotated[T | None, _OffsetWrapper(optional=True)]
TypedOffset = Annotated[T, _TypedOffsetWrapper(optional=False)]
OptionalTypedOffset = Annotated[T | None, _TypedOffsetWrapper(optional=True)]


class _TableKind(Kind):
    def __init__(self, item: Kind) -> None:
        item_format = item.format
        if item_format is None:
            raise TypeError("tables can only hold values of a fixed size")

        item_size = struct.calcsize("<" + item_format)
        if item_size == 0:
            raise TypeError("table items must occupy at least one byte")

        self.item = item
        self.item_format = item_format
        self.item_size = item_size

    @property
    def alignment(self) -> int:
        return WORD_SIZE

    def read(self, context: ReadContext, offset: int) -> tuple[Any, int]:
        """Read the table. A tolerant context cuts a count that doesn't fit and reads entries that fail as None."""
        reader = context.reader
        count = reader.u32_at(offset)
        first = offset + WORD_SIZE
        skipped = context.skipped
        fits = max(0, reader.size - first) // self.item_size
        if skipped is not None and count > fits:
            skipped.append(
                FormatError(f"a table counts {count} entries but only {fits} fit", offset=offset, code="bad-count")
            )
            count = fits

        records = reader.unpack_records_at(first, self.item_format, count)

        items = []
        for index, values in enumerate(records):
            position = first + index * self.item_size
            try:
                items.append(self.item.decode(context, values, position))
            except PysarCoreError as error:
                add_to_path(error, index)
                if skipped is None:
                    raise

                skipped.append(error)
                items.append(None)

        return items, first + count * self.item_size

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


Table = Annotated[list[T], _TableWrapper()]


class NullRef(Kind):
    is_field = False

    def __init__(self, table: str) -> None:
        self.table = table

    @property
    def alignment(self) -> int:
        return WORD_SIZE

    @property
    def format(self) -> str:
        return REF_FORMAT

    @property
    def value_count(self) -> int:
        return 3

    def decode(self, context: ReadContext, values: tuple[Any, ...], offset: int) -> Any:
        if not DataRef(*values).is_null:
            raise UnsupportedError(f"unsupported table type {self.table!r}", offset=offset)

        return None

    def encode(self, context: WriteContext, value: Any, offset: int) -> tuple[Any, ...]:
        return (0, 0, 0)


class _SampleRate(Kind):
    @property
    def format(self) -> str:
        return "BH"

    @property
    def value_count(self) -> int:
        return 2

    def decode(self, context: ReadContext, values: tuple[Any, ...], offset: int) -> Any:
        high, low = values
        return high << 16 | low

    def encode(self, context: WriteContext, value: Any, offset: int) -> tuple[Any, ...]:
        return (value >> 16, value & 0xFFFF)


SampleRate = Annotated[int, _SampleRate()]
