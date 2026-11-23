"""Describe the storage of binary record fields.

Kind defines fixed-size encoding and variable-size reading or writing. Struct annotations normally use the numeric
aliases and wrappers exported by binary.structs. Padding and computed counts occupy bytes without becoming dataclass
    fields.
"""

import struct
from typing import TYPE_CHECKING, Annotated, Any, get_origin

from pysar_core.errors import FormatError, PysarCoreError, UnsupportedError, WriteError
from pysar_core.versions import Feature, Version

if TYPE_CHECKING:
    from pysar_core.binary.contexts import ReadContext, WriteContext


def format_size(fmt: str) -> int:
    """Measure a struct format using standard sizes without native alignment."""
    return struct.calcsize("=" + fmt)


class Kind:
    """Define one field's inline encoding and alignment. Non-field kinds can occupy bytes without storing attributes."""

    is_field = True

    @property
    def alignment(self) -> int:
        return 1

    def alignment_for(self, version: Version | None) -> int:

        return self.alignment

    @property
    def format(self) -> str | None:
        """Struct format without a byte-order prefix. None selects variable-size read() and write()."""
        return None

    @property
    def value_count(self) -> int:
        """Number of values consumed by struct packing. Padding consumes none and a byte string consumes one."""
        return 1

    def decode(self, context: "ReadContext", values: tuple[Any, ...], offset: int) -> Any:
        return values[0]

    def encode(self, context: "WriteContext", value: Any, offset: int) -> tuple[Any, ...]:
        return (value,)

    def read(self, context: "ReadContext", offset: int) -> tuple[Any, int]:
        """Return the value and the byte offset after its inline data."""
        raise NotImplementedError(f"{type(self).__name__} uses fixed-size encoding")

    def write(self, context: "WriteContext", value: Any) -> None:
        raise NotImplementedError(f"{type(self).__name__} uses fixed-size encoding")


class Number(Kind):
    def __init__(self, code: str) -> None:
        self.code = code
        self.size = format_size(code)

    @property
    def alignment(self) -> int:

        return self.size

    @property
    def format(self) -> str:
        return self.code


class Boolean(Number):
    """Decode any nonzero stored number as True. Encoding writes zero or one."""

    def decode(self, context: "ReadContext", values: tuple[Any, ...], offset: int) -> Any:
        return bool(values[0])

    def encode(self, context: "WriteContext", value: Any, offset: int) -> tuple[Any, ...]:
        return (int(value),)


class Padding(Kind):
    """Skip uninterpreted bytes when reading and write zeros. Optional feature conditions control their presence."""

    is_field = False

    def __init__(
        self, size: int, *, when_feature_present: Feature | None = None, when_feature_absent: Feature | None = None
    ) -> None:

        if when_feature_present is not None and when_feature_absent is not None:
            raise TypeError("padding accepts when_feature_present or when_feature_absent, not both")

        self.size = size
        self.feature = when_feature_present or when_feature_absent
        self.requires_feature = when_feature_present is not None

    def present_in(self, version: Version) -> bool:

        if self.feature is None:
            return True

        has_feature = self.feature.available_in(version)
        if self.requires_feature:
            return has_feature

        return not has_feature

    @property
    def format(self) -> str:
        return f"{self.size}x"

    @property
    def value_count(self) -> int:
        return 0

    def decode(self, context: "ReadContext", values: tuple[Any, ...], offset: int) -> Any:
        return None

    def encode(self, context: "WriteContext", value: Any, offset: int) -> tuple[Any, ...]:
        return ()


class Reserved(Padding):
    """Require zero-filled reserved bytes. Nonzero content raises UnsupportedError."""

    @property
    def format(self) -> str:
        return f"{self.size}s"

    @property
    def value_count(self) -> int:
        return 1

    def decode(self, context: "ReadContext", values: tuple[Any, ...], offset: int) -> Any:
        (data,) = values

        if any(data):
            raise UnsupportedError(f"reserved bytes must be zero, got {data!r}", offset=offset, code="bad-value")

        return None

    def encode(self, context: "WriteContext", value: Any, offset: int) -> tuple[Any, ...]:
        return (bytes(self.size),)


def _number_kind(hint: Any) -> Number:
    if get_origin(hint) is Annotated:
        number = hint.__metadata__[-1]
        if isinstance(number, Number):
            return number

    raise TypeError(f"count requires a numeric field annotation, got {hint!r}")


class Count(Kind):
    """Store a shared length for the named list fields. The count is computed during writing."""

    is_field = False

    def __init__(self, number: Any, *fields: str) -> None:
        self.number = _number_kind(number)
        self.fields = fields

    @property
    def alignment(self) -> int:
        return self.number.alignment

    @property
    def format(self) -> str | None:
        return self.number.format

    def length(self, context: "ReadContext", name: str) -> int:
        length = int(context.field(name))

        if length < 0:
            raise FormatError(
                f"count field {name!r} must be nonnegative, got {length}", offset=context.struct_start, code="bad-count"
            )

        return length

    def stored_value(self, context: "WriteContext", length: int) -> int:
        return length

    def encode(self, context: "WriteContext", value: Any, offset: int) -> tuple[Any, ...]:

        stored = [name for name in self.fields if context.stores(name)]
        lengths = {len(context.field(name)) for name in stored}

        if len(lengths) > 1:
            raise WriteError(
                f"list lengths differ: {' / '.join(f'{name}={len(context.field(name))}' for name in stored)}"
            )

        length = lengths.pop() if lengths else 0
        return (self.stored_value(context, length),)


class RangeEnd(Count):
    """Store an inclusive range end and derive the list length from its start field."""

    def __init__(self, number: Any, start: str, *fields: str) -> None:
        super().__init__(number, *fields)
        self.start = start

    def length(self, context: "ReadContext", name: str) -> int:
        first: int = context.field(self.start)
        last: int = context.field(name)

        if last < first:
            raise FormatError(
                f"range end {name!r} is {last}, before start {self.start!r} at {first}",
                offset=context.struct_start,
                code="bad-count",
            )

        return last - first + 1

    def stored_value(self, context: "WriteContext", length: int) -> int:
        if length == 0:
            raise WriteError("an inclusive range cannot be empty")

        return int(context.field(self.start)) + length - 1


class ImpliedCount(Count):
    """Reserve no bytes for a count supplied by a format-specific subclass."""

    def __init__(self, *fields: str) -> None:

        self.fields = fields

    @property
    def alignment(self) -> int:
        return 1

    @property
    def format(self) -> str:
        return ""

    @property
    def value_count(self) -> int:
        return 0

    def decode(self, context: "ReadContext", values: tuple[Any, ...], offset: int) -> int:
        raise NotImplementedError(f"{type(self).__name__} must supply its count when decoding")

    def encode(self, context: "WriteContext", value: Any, offset: int) -> tuple[Any, ...]:
        return ()


class CString(Kind):
    """Store ASCII text followed by a zero byte."""

    def read(self, context: "ReadContext", offset: int) -> tuple[Any, int]:
        text = context.reader.cstring_at(offset)
        return text, offset + len(text) + 1

    def write(self, context: "WriteContext", value: Any) -> None:
        context.writer.cstring(value)


class Wrapper:
    """Build a field kind from the inner type of an Annotated declaration."""

    def wrap(self, inner: Any) -> Kind:
        raise NotImplementedError


def add_to_path(error: PysarCoreError, step: str | int) -> None:
    error.struct_path = (step, *error.struct_path)


class FixedArray(Kind):
    """Encode a tuple with a fixed element count. Elements must have fixed-size formats."""

    def __init__(self, item: Kind, length: int) -> None:
        self.item = item
        self.length = length

    @property
    def alignment(self) -> int:
        return self.item.alignment

    @property
    def format(self) -> str:
        return self._item_format * self.length

    @property
    def value_count(self) -> int:
        return self.item.value_count * self.length

    def decode(self, context: "ReadContext", values: tuple[Any, ...], offset: int) -> Any:
        item = self.item
        values_per_element = item.value_count
        bytes_per_element = format_size(self._item_format)

        elements = []
        for index in range(self.length):
            value_start = index * values_per_element
            value_end = value_start + values_per_element
            element_values = values[value_start:value_end]
            element_offset = offset + index * bytes_per_element
            try:
                element = item.decode(context, element_values, element_offset)
            except PysarCoreError as error:
                add_to_path(error, index)
                raise

            elements.append(element)

        return tuple(elements)

    def encode(self, context: "WriteContext", value: Any, offset: int) -> tuple[Any, ...]:
        if len(value) != self.length:
            raise WriteError(f"expected {self.length} array elements, got {len(value)}")

        item = self.item
        size = format_size(self._item_format)

        values: list[Any] = []
        for i, element in enumerate(value):
            context.steps.append(i)
            values.extend(item.encode(context, element, offset + i * size))
            context.steps.pop()

        return tuple(values)

    @property
    def _item_format(self) -> str:
        item_format = self.item.format

        if item_format is None:
            raise TypeError(f"fixed array elements require a fixed size, got {type(self.item).__name__}")

        return item_format


class CountedList(Kind):
    """Read a list using the count associated with its enclosing field."""

    def __init__(self, item: Kind) -> None:
        self.item = item

    @property
    def alignment(self) -> int:
        return self.item.alignment

    def alignment_for(self, version: Version | None) -> int:
        return self.item.alignment_for(version)

    def read(self, context: "ReadContext", offset: int) -> tuple[Any, int]:
        count = context.list_length()
        if count == 0:
            return [], offset

        fmt = self.item.format
        if fmt is not None and (size := format_size(fmt)) > 0:
            return self._read_fixed(context, offset, count, fmt, size)

        items = []
        position = offset
        for index in range(count):
            try:
                item, position = context.read_with_end(self.item, position)
            except PysarCoreError as error:
                add_to_path(error, index)
                raise

            items.append(item)

        return items, position

    def _read_fixed(self, context: "ReadContext", offset: int, count: int, fmt: str, size: int) -> tuple[Any, int]:

        reader = context.reader
        available = max(0, reader.size - offset) if offset >= 0 else 0
        if count > available // size:
            index = available // size
            try:
                reader.check(offset + index * size, size)
            except FormatError as error:
                add_to_path(error, index)
                raise

        end_offset = offset + count * size
        item = self.item

        # Subclasses can validate or follow references. Only these exact kinds can bypass decode().
        if type(item) in (Number, Boolean) and len(fmt) == 1 and fmt in "bBhHiIlLqQefd":
            values = reader.unpack_at(offset, f"{count}{fmt}")
            if type(item) is Boolean:
                return [bool(value) for value in values], end_offset
            return list(values), end_offset

        items = []
        for index, values in enumerate(reader.iter_records_at(offset, fmt, count)):
            try:
                value = context.decode(item, values, offset + index * size)
            except PysarCoreError as error:
                add_to_path(error, index)
                raise
            items.append(value)

        return items, end_offset

    def write(self, context: "WriteContext", value: Any) -> None:
        for index, item in enumerate(value):
            context.steps.append(index)
            context.write_inline(self.item, item)
            context.steps.pop()


u8 = Annotated[int, Number("B")]
s8 = Annotated[int, Number("b")]
u16 = Annotated[int, Number("H")]
s16 = Annotated[int, Number("h")]
u32 = Annotated[int, Number("I")]
s32 = Annotated[int, Number("i")]
f32 = Annotated[float, Number("f")]
f64 = Annotated[float, Number("d")]
bool8 = Annotated[bool, Boolean("B")]
bool16 = Annotated[bool, Boolean("H")]
cstring = Annotated[str, CString()]
