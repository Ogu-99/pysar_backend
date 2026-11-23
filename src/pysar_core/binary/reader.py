"""Read bounded values and strings from binary buffers.

BinaryReader keeps a byte cursor and provides offset-based reads that leave it unchanged.
Malformed data raises FormatError with its byte offset. Compiled struct formats are shared across readers.
"""

import builtins
import mmap
import struct
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from typing import Any, Self

from pysar_core.errors import FormatError
from pysar_core.platform import ByteOrder

Buffer = bytes | bytearray | memoryview | mmap.mmap

CSTRING_CHUNK = 64
COMPILED_FORMATS = 1024


@lru_cache(maxsize=COMPILED_FORMATS)
def compile_struct(byte_order: ByteOrder, fmt: str) -> struct.Struct:
    """Cache an explicitly ordered struct format without native alignment."""
    return struct.Struct(byte_order.value + fmt)


class BinaryReader:
    """Borrow a contiguous buffer for byte-oriented reads. Noncontiguous views are copied."""

    def __init__(self, data: Buffer, byte_order: ByteOrder = ByteOrder.BIG) -> None:
        if isinstance(data, memoryview):
            if not data.c_contiguous:
                data = data.tobytes()
            elif data.ndim != 1 or data.format != "B":
                data = data.cast("B")
        self.data = data
        self.pos = 0
        self.byte_order = byte_order

    @property
    def byte_order(self) -> ByteOrder:
        return self._byte_order

    @byte_order.setter
    def byte_order(self, byte_order: ByteOrder) -> None:
        self._byte_order = byte_order

        self._structs: dict[str, struct.Struct] = {}
        self._u16 = compile_struct(byte_order, "H")
        self._s16 = compile_struct(byte_order, "h")
        self._u32 = compile_struct(byte_order, "I")
        self._s32 = compile_struct(byte_order, "i")
        self._f32 = compile_struct(byte_order, "f")

    @property
    def size(self) -> int:
        return len(self.data)

    def check(self, offset: int, length: int) -> None:
        if length < 0:
            raise FormatError(f"read length must be nonnegative, got {length}", offset=offset, code="bad-count")

        if offset < 0:
            raise FormatError(f"read offset must be nonnegative, got {offset}", offset=offset, code="bad-offset")

        end_offset = offset + length
        if end_offset > len(self.data):
            # Reads that start inside the data were cut short. Reads that start past its end followed a bad offset.
            raise FormatError(
                f"cannot read {length} bytes ending at 0x{end_offset:X}, buffer has {len(self.data)} bytes",
                offset=offset,
                code="truncated" if offset < len(self.data) else "bad-offset",
            )

    def seek(self, offset: int) -> None:
        if not 0 <= offset <= len(self.data):
            raise FormatError(
                f"seek offset must be between 0 and {len(self.data)}, got {offset}", offset=offset, code="bad-offset"
            )

        self.pos = offset

    @contextmanager
    def at(self, offset: int) -> Iterator[Self]:
        """Restore the previous cursor after the block exits or raises."""
        previous = self.pos
        self.seek(offset)

        try:
            yield self
        finally:
            self.pos = previous

    def u8(self) -> int:
        return self.data[self._advance(1)]

    def s8(self) -> int:
        value = self.u8()
        return value - 0x100 if value & 0x80 else value

    def u16(self) -> int:
        return self._read_int(self._u16)

    def s16(self) -> int:
        return self._read_int(self._s16)

    def u24(self) -> int:
        return int.from_bytes(self.bytes(3), self.byte_order.int_order)

    def u32(self) -> int:
        return self._read_int(self._u32)

    def s32(self) -> int:
        return self._read_int(self._s32)

    def f32(self) -> float:
        offset = self._advance(self._f32.size)
        value: float = self._f32.unpack_from(self.data, offset)[0]
        return value

    def unpack(self, fmt: str) -> tuple[Any, ...]:
        values = self.unpack_at(self.pos, fmt)
        self.pos += self._struct(fmt).size
        return values

    def bytes(self, count: int) -> bytes:
        data = self.bytes_at(self.pos, count)
        self.pos += count
        return data

    def magic(self) -> str:
        """Read four ASCII signature bytes. Non-ASCII bytes raise FormatError."""
        offset = self.pos
        raw = self.bytes(4)
        if not raw.isascii():
            raise FormatError(f"signature must contain four ASCII bytes, got {raw!r}", offset=offset, code="bad-magic")

        return raw.decode("ascii")

    def cstring(self, encoding: str = "ascii") -> str:
        """Read a terminated string and leave the cursor after its zero byte.

        Missing terminators or undecodable bytes raise FormatError. Failed decoding leaves the cursor unchanged.
        """
        start = self.pos
        end = self._find_terminator(start)
        try:
            text = bytes(self.data[start:end]).decode(encoding)
        except UnicodeDecodeError as error:
            raise FormatError(f"cannot decode string as {encoding!r}", offset=start, code="bad-string") from error

        self.pos = end + 1
        return text

    def _read_int(self, compiled: struct.Struct) -> int:
        value: int = compiled.unpack_from(self.data, self._advance(compiled.size))[0]
        return value

    def _advance(self, size: int) -> int:
        offset = self.pos

        if offset + size > len(self.data):
            self.check(offset, size)

        self.pos = offset + size
        return offset

    def _find_terminator(self, start: int) -> int:
        data = self.data
        if not isinstance(data, memoryview):
            end = data.find(b"\0", start)
            if end < 0:
                raise FormatError("string has no terminator", offset=start, code="bad-string")

            return end

        position = start
        while position < len(data):
            chunk = bytes(data[position : position + CSTRING_CHUNK])
            found = chunk.find(b"\0")
            if found >= 0:
                return position + found

            position += len(chunk)

        raise FormatError("string has no terminator", offset=start, code="bad-string")

    def unpack_at(self, offset: int, fmt: str) -> tuple[Any, ...]:
        compiled = self._struct(fmt)

        if offset >= 0:
            try:
                return compiled.unpack_from(self.data, offset)
            except struct.error:
                pass

        self.check(offset, compiled.size)
        raise FormatError(f"cannot unpack format {fmt!r}", offset=offset)

    def byte_order_at(self, offset: int) -> ByteOrder:
        raw = self.bytes_at(offset, len(ByteOrder.BIG.bom))
        try:
            return ByteOrder.from_bom(raw)
        except ValueError as error:
            raise FormatError(f"expected a byte order mark, got {raw!r}", offset=offset, code="bad-magic") from error

    def unpack_records_at(self, offset: int, fmt: str, count: int) -> list[tuple[Any, ...]]:
        return list(self.iter_records_at(offset, fmt, count))

    def iter_records_at(self, offset: int, fmt: str, count: int) -> Iterator[tuple[Any, ...]]:
        """Iterate fixed-size records without moving the cursor or copying the buffer."""
        compiled = self._struct(fmt)
        return compiled.iter_unpack(self.view_at(offset, compiled.size * count))

    def u32_at(self, offset: int) -> int:
        self.check(offset, self._u32.size)
        value: int = self._u32.unpack_from(self.data, offset)[0]
        return value

    def bytes_at(self, offset: int, count: int) -> builtins.bytes:
        self.check(offset, count)
        return bytes(self.data[offset : offset + count])

    def view_at(self, offset: int, count: int) -> memoryview:
        """Return a byte view of a checked range. Release it before resizing or closing the backing buffer."""
        self.check(offset, count)
        return memoryview(self.data)[offset : offset + count]

    def cstring_at(self, offset: int, encoding: str = "ascii") -> str:
        with self.at(offset):
            return self.cstring(encoding)

    def _struct(self, fmt: str) -> struct.Struct:
        compiled = self._structs.get(fmt)
        if compiled is None:
            compiled = self._structs[fmt] = compile_struct(self.byte_order, fmt)

        return compiled
