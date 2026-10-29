import struct
from typing import TYPE_CHECKING, Annotated, Any, get_origin

from pysar_core.errors import FormatError, PysarCoreError, UnsupportedError, WriteError
from pysar_core.versions import Feature, Version

if TYPE_CHECKING:
    from pysar_core.binary.contexts import ReadContext, WriteContext


def format_size(fmt: str) -> int:
    """Returns sizeof(fmt) """
    return struct.calcsize("=" + fmt) # use "=" so we use native byte order without padding through alignment
                                      # If you don't believe me, look here
                                      # https://docs.python.org/3/library/struct.html#byte-order-size-and-alignment


class Kind:
    """
    The encoding type for a field of a struct, or more simple:
    the datatype of a struct field, such as

    a number   (u8, u16, count, ...)
    a boolean

    but also "special kinds" like a count, padding etc.
    So this class describes, of what kind a field inside a structure is.
    """

    # If this is set to "True", this is an actual field of the dataclass
    # i.e. u32 magic would have is_field = True
    #
    # But we don't want everything of the structure to be an actual field of the
    # dataclass, say you have this struct:
    #
    # struct A {
    #    u32 magic;     (=> is_field = true)
    #    u16 version;   (=> is_field = true)
    #    u16 padding;   (=> is_field = false)
    # }
    #
    # We don't really care about the padding and don't want it as an actual field
    # in our dataclass BUT we need to account for that while reading/writing the struct,
    # so we can set a padding to is_field = false, resulting in (hypothetically):
    #
    # @dataclass()
    # class A:
    #    magic:   u32
    #    version: u16
    #

    is_field = True

    @property
    def alignment(self) -> int:
        return 1  # 1 is basically no alignment, like u8 aren't aligned

    def alignment_for(self, version: Version | None) -> int:
        """Returns the alignment of a specific version"""
        return self.alignment

    @property
    def format(self) -> str | None:
        """
        Returns the format string for this kind without explicit byte order.

        If the kind cannot be described by a standard Python format, i.e. a
        zero-terminated string (having an unknown size until its computed)
        this function will return None.
        """
        return None

    @property
    def value_count(self) -> int:
        # Idk how else to explain it
        """How many separate values struct.unpack() returns for this kind.
        See this table of examples:

        Format | Unpacked result | value_count |
        "H"       (500,)               1
        "3H"     (10, 20, 30)          3
        "4s"      (b"abcd",)           1
        "4x"        ()                 0 (padding produces nothing)
        """
        return 1

    def decode(self, context: "ReadContext", values: tuple[Any, ...], offset: int) -> Any:
        return values[0]

    def encode(self, context: "WriteContext", value: Any, offset: int) -> tuple[Any, ...]:
        return (value,)

    def read(self, context: "ReadContext", offset: int) -> tuple[Any, int]:
        """Read at offset and return (value, end_offset)"""
        raise NotImplementedError(f"{type(self).__name__} has a fixed size")

    def write(self, context: "WriteContext", value: Any) -> None:
        raise NotImplementedError(f"{type(self).__name__} has a fixed size")


#
# Declaration of "base kinds", such as Number and Boolean
# and several other byte kinds.
#


class Number(Kind):
    """A number of any type (u8, u16, ...)"""

    def __init__(self, code: str) -> None:
        self.code = code
        self.size = format_size(code)

    @property
    def alignment(self) -> int:
        # A number is aligned to its size
        return self.size

    @property
    def format(self) -> str:
        return self.code


class Boolean(Number): # see we even inherit from Number
    """0 or 1 interpreted as a boolean"""

    def decode(self, context: "ReadContext", values: tuple[Any, ...], offset: int) -> Any:
        return bool(values[0])

    def encode(self, context: "WriteContext", value: Any, offset: int) -> tuple[Any, ...]:
        return (int(value),)


# todo: document this when I have time
class Padding(Kind):
    is_field = False

    def __init__(
        self,
        size: int,
        *,
        when_feature_present: Feature | None = None,
        when_feature_absent: Feature | None = None,
    ) -> None:

        if when_feature_present is not None and when_feature_absent is not None:
            raise TypeError("Cannot have when_feature_present or when_feature_absent defined simultaneously")

        self.size = size
        self.feature = when_feature_present or when_feature_absent
        self.requires_feature = when_feature_present is not None

    def present_in(self, version: Version) -> bool:
        """Return whether the selected version includes these padding bytes."""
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
    """Reserved bytes with unknown meaning, which are always. This is NOT a padding"""

    @property
    def format(self) -> str:
        return f"{self.size}s"

    @property
    def value_count(self) -> int:
        return 1

    def decode(self, context: "ReadContext", values: tuple[Any, ...], offset: int) -> Any:
        (data,) = values

        if any(data):
            raise UnsupportedError("Reserved bytes that aren't zero are not supported", offset=offset)

        return None

    def encode(self, context: "WriteContext", value: Any, offset: int) -> tuple[Any, ...]:
        return (bytes(self.size),)


# document this or I will get flamed
def _number_kind(hint: Any) -> Number:
    if get_origin(hint) is Annotated:
        number = hint.__metadata__[-1]
        if isinstance(number, Number):
            return number

    raise TypeError(f"A Count has to be a number type, not {hint!r}")

# todo: document this or I will get flamed
class Count(Kind):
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
                f"{name} counts a negative number of values: {length}",
                offset=context.struct_start
            )

        return length

    def stored_value(self, context: "WriteContext", length: int) -> int:
        return length

    def encode(self, context: "WriteContext", value: Any, offset: int) -> tuple[Any, ...]:
        # remove all list that the file version does not have
        stored = [name for name in self.fields if context.stores(name)]
        lengths = {len(context.field(name)) for name in stored}

        if len(lengths) > 1:
            names = " and ".join(stored)
            raise WriteError(f"{names} need the same number of values")

        length = lengths.pop() if lengths else 0
        return (self.stored_value(context, length),)


class RangeEnd(Count):
    def __init__(self, number: Any, start: str, *fields: str) -> None:
        super().__init__(number, *fields)
        self.start = start

    def length(self, context: "ReadContext", name: str) -> int:
        first: int = context.field(self.start)
        last: int = context.field(name)

        if last < first:
            raise FormatError(
                f"{name} ends a range at {last}, before its start {first}",
                offset=context.struct_start
            )

        return last - first + 1

    def stored_value(self, context: "WriteContext", length: int) -> int:
        if length == 0:
            raise WriteError("A range needs at least one value")

        return int(context.field(self.start)) + length - 1


class ImpliedCount(Count):
    def __init__(self, number: Any, *fields: str) -> None:
        # there's no number to read or write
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
        raise NotImplementedError(f"{type(self).__name__} id invalid")

    def encode(self, context: "WriteContext", value: Any, offset: int) -> tuple[Any, ...]:
        return ()


class CString(Kind):
    """A zero terminated ASCII string"""

    def read(self, context: "ReadContext", offset: int) -> tuple[Any, int]:
        text = context.reader.cstring_at(offset)
        return text, offset + len(text) + 1

    def write(self, context: "WriteContext", value: Any) -> None:
        context.writer.cstring(value)


# Used to wrap out types, i.e. if we need a u16 ref, so
# Ref[u16]
class Wrapper:
    def wrap(self, inner: Any) -> Kind:
        raise NotImplementedError


def add_to_path(error: PysarCoreError, step: str | int) -> None:
    error.struct_path = (step, *error.struct_path)

# todo: better documentation, better code, because otherwise I will get crucified
class FixedArray(Kind):
    """
    A fixed number of values of one kind
    """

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
            raise WriteError(f"Expected length {self.length} but got {len(value)}")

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
            raise TypeError("A fixed array can only hold values of a fixed size")

        return item_format


class CountedList(Kind):
    """A list of one type with N elements, where N is included in the data"""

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

    def _read_fixed(
            self,
            context: "ReadContext",
            offset: int,
            count: int,
            fmt: str,
            size: int
    ) -> tuple[Any, int]:

        # Use this function to batch read a list with fixed-sized/known-sized
        # elements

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
        # Only these exact kinds need no decoding context. Subclasses may
        # validate values or follow references in their decode() methods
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


#
# The types that fields are annotated with
#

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
