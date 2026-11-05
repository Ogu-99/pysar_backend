"""Assemble binary output with deferred fields and borrowed data.

BinaryWriter appends values and fills reserved slots after their offsets are known. attach() retains external buffers
without copying. parts() exposes the resulting segments and getvalue() joins them into bytes.
"""

import struct
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Self

from pysar_core.binary.reader import Buffer, compile_struct
from pysar_core.errors import WriteError
from pysar_core.platform import ByteOrder


@dataclass(frozen=True, slots=True)
class Slot:
    """Identify a reserved field by its absolute byte offset and struct format."""

    offset: int
    fmt: str


class Parts:
    """Borrow byte segments and copy noncontiguous views. Keep borrowed buffers unchanged until serialization."""

    def __init__(self, parts: Iterable[Buffer] = ()) -> None:
        segments = (_byte_buffer(part) for part in parts)
        self.parts = [part for part in segments if len(part)]
        self.size = sum(map(len, self.parts))

    def __len__(self) -> int:
        return self.size

    def __bytes__(self) -> bytes:
        return b"".join(self.parts)

    def cut(self, size: int) -> Self:
        """Borrow the first size bytes. A size larger than the output keeps every segment."""
        kept: list[Buffer] = []
        for part in self.parts:
            if size <= 0:
                break

            kept.append(part if len(part) <= size else memoryview(part)[:size])
            size -= len(part)

        return type(self)(kept)


def view_of(data: Buffer | Parts) -> memoryview:
    """Return a contiguous byte view. Noncontiguous views and multiple Parts segments are copied."""
    if isinstance(data, Parts):
        data = data.parts[0] if len(data.parts) == 1 else bytes(data)

    view = memoryview(data)
    return view.cast("B") if view.c_contiguous else memoryview(view.tobytes())


def _byte_buffer(data: Buffer) -> Buffer:
    if isinstance(data, memoryview) and (data.ndim != 1 or data.format != "B" or not data.c_contiguous):
        return view_of(data)
    return data


class BinaryWriter:
    """Write owned segments around borrowed buffers. Attached buffers cannot be overwritten through this writer."""

    def __init__(self, byte_order: ByteOrder = ByteOrder.BIG) -> None:
        self.data = bytearray()
        self._byte_order = byte_order

        self._before: list[Buffer] = []
        self._written: list[tuple[int, bytearray]] = []

        self._start = 0
        self._structs: dict[str, struct.Struct] = {}

    def __len__(self) -> int:
        return self.pos

    @property
    def byte_order(self) -> ByteOrder:
        return self._byte_order

    @property
    def pos(self) -> int:
        return self._start + len(self.data)

    def getvalue(self) -> bytes:
        return bytes(self.parts())

    def parts(self) -> Parts:
        return Parts([*self._before, self.data])

    def write(self, data: Buffer) -> None:
        self.data += _byte_buffer(data)

    def attach(self, data: Buffer | Parts) -> None:
        """Append borrowed data and begin a new writable segment.

        Noncontiguous views are copied. Keep borrowed data unchanged until serialization.
        """
        if isinstance(data, memoryview):
            data = _byte_buffer(data)
        self._written.append((self._start, self.data))
        self._before.append(self.data)
        self._before += data.parts if isinstance(data, Parts) else [data]
        self._start += len(self.data) + len(data)
        self.data = bytearray()

    def zeros(self, count: int) -> None:
        self.data += bytes(count)

    def align(self, alignment: int, base: int = 0) -> None:
        self.zeros(-(self.pos - base) % alignment)

    def pack(self, fmt: str, *values: Any) -> None:
        self.data += self._pack(fmt, values, self.pos)

    def u8(self, value: int) -> None:
        self.pack("B", value)

    def s8(self, value: int) -> None:
        self.pack("b", value)

    def u16(self, value: int) -> None:
        self.pack("H", value)

    def s16(self, value: int) -> None:
        self.pack("h", value)

    def u24(self, value: int) -> None:
        if not 0 <= value <= 0xFFFFFF:
            raise WriteError(f"value must fit in an unsigned 24-bit field, got {value!r}")

        self.write(value.to_bytes(3, self.byte_order.int_order))

    def u32(self, value: int) -> None:
        self.pack("I", value)

    def s32(self, value: int) -> None:
        self.pack("i", value)

    def f32(self, value: float) -> None:
        self.pack("f", value)

    def cstring(self, text: str, encoding: str = "ascii") -> None:
        """Append encoded text and a zero terminator. Embedded zero bytes raise WriteError."""
        try:
            encoded = text.encode(encoding)
        except UnicodeEncodeError as error:
            raise WriteError(f"cannot encode string {text!r} as {encoding!r}") from error

        if b"\0" in encoded:
            raise WriteError(f"string {text!r} contains a zero byte when encoded as {encoding!r}")

        self.write(encoded + b"\0")

    def reserve(self, fmt: str) -> Slot:
        """Append a zero-filled field and return the slot used to fill it."""
        slot = Slot(self.pos, fmt)
        self.zeros(self._struct(fmt).size)
        return slot

    def fill(self, slot: Slot, *values: Any) -> None:
        packed = self._pack(slot.fmt, values, slot.offset)
        self.write_at(slot.offset, packed)

    def write_at(self, offset: int, data: Buffer) -> None:
        """Overwrite an owned segment without extending it or changing attached data."""
        data = _byte_buffer(data)
        if offset < 0:
            raise ValueError(f"cannot overwrite bytes at negative offset {offset}")

        start, written = self._written_at(offset)
        end = offset - start + len(data)
        if offset < start or end > len(written):
            raise ValueError(f"cannot overwrite {len(data)} bytes at 0x{offset:X}: range is outside a writable segment")

        written[offset - start : end] = data

    def _written_at(self, offset: int) -> tuple[int, bytearray]:
        if offset >= self._start:
            return self._start, self.data

        for start, written in reversed(self._written):
            if start <= offset:
                return start, written

        return 0, bytearray()

    def _struct(self, fmt: str) -> struct.Struct:
        compiled = self._structs.get(fmt)
        if compiled is None:
            compiled = self._structs[fmt] = compile_struct(self.byte_order, fmt)

        return compiled

    def _pack(self, fmt: str, values: tuple[Any, ...], offset: int) -> bytes:
        try:
            return self._struct(fmt).pack(*values)
        except (struct.error, OverflowError) as error:
            raise WriteError(f"cannot pack {values!r} as {fmt!r} at 0x{offset:X}") from error
