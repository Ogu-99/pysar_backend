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

CSTRING_CHUNK = 64       # How many bytes cstring() looks at a time while searching for the terminator
COMPILED_FORMATS = 1024  # How many compiled formats the program keeps


@lru_cache(maxsize=COMPILED_FORMATS)
def compile_struct(byte_order: ByteOrder, fmt: str) -> struct.Struct:
    """Return a compiled struct format"""
    return struct.Struct(byte_order.value + fmt)


class BinaryReader:
    def __init__(self, data: Buffer, byte_order: ByteOrder = ByteOrder.BIG) -> None:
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
            raise FormatError(f"Read length cannot be negative: {length}", offset=offset)

        if offset < 0:
            raise FormatError(f"Read offset cannot be negative: {offset}", offset=offset)

        end_offset = offset + length
        if end_offset > len(self.data):
            raise FormatError((
                f"Cannot read {length} bytes: read ends at 0x{end_offset:X}, "
                f"past the end of the {len(self.data)}-byte buffer"
            ), offset=offset)

    def seek(self, offset: int) -> None:
        if not 0 <= offset <= len(self.data):
            raise FormatError(f"The offset is out of bounds (0x{len(self.data):X} bytes)", offset=offset)

        self.pos = offset

    @contextmanager
    def at(self, offset: int) -> Iterator[Self]:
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
        """Read several values at once"""
        values = self.unpack_at(self.pos, fmt)
        self.pos += self._struct(fmt).size
        return values

    def bytes(self, count: int) -> bytes:
        data = self.bytes_at(self.pos, count)
        self.pos += count
        return data

    def magic(self) -> str:
        """Read a four character signature"""
        offset = self.pos
        raw = self.bytes(4)
        if not raw.isascii():
            raise FormatError(f"Invalid signature {raw!r}", offset=offset)

        return raw.decode("ascii")

    def cstring(self, encoding: str = "ascii") -> str:
        """Read a zero terminated string"""
        start = self.pos
        end = self._find_terminator(start)
        try:
            text = bytes(self.data[start:end]).decode(encoding)
        except UnicodeDecodeError:
            # suppress chaining the exceptions
            raise FormatError(f"Invalid string encoding ({encoding})", offset=start) from None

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
                raise FormatError("The string has no terminator", offset=start)

            return end

        position = start
        while position < len(data):
            chunk = bytes(data[position : position + CSTRING_CHUNK])
            found = chunk.find(b"\0")
            if found >= 0:
                return position + found

            position += len(chunk)

        raise FormatError("The string has no terminator", offset=start)

    def unpack_at(self, offset: int, fmt: str) -> tuple[Any, ...]:
        compiled = self._struct(fmt)

        if offset >= 0:
            try:
                return compiled.unpack_from(self.data, offset)
            except struct.error:
                pass

        self.check(offset, compiled.size)
        raise FormatError(f"Can't read {fmt!r}", offset=offset)

    def byte_order_at(self, offset: int) -> ByteOrder:
        raw = self.bytes_at(offset, len(ByteOrder.BIG.bom))
        try:
            return ByteOrder.from_bom(raw)
        except ValueError:
            raise FormatError(f"Expected a byte order mark, got {raw.hex()}", offset=offset) from None

    def unpack_records_at(self, offset: int, fmt: str, count: int) -> list[tuple[Any, ...]]:
        return list(self.iter_records_at(offset, fmt, count))

    def iter_records_at(self, offset: int, fmt: str, count: int) -> Iterator[tuple[Any, ...]]:
        """unpack records without copying it"""
        compiled = self._struct(fmt)
        return compiled.iter_unpack(self.view_at(offset, compiled.size * count))

    def u32_at(self, offset: int) -> int:
        self.check(offset, self._u32.size)
        value: int = self._u32.unpack_from(self.data, offset)[0]
        return value

    # The method bytes() hides the built-in type from here on in the class
    def bytes_at(self, offset: int, count: int) -> builtins.bytes:
        self.check(offset, count)
        return bytes(self.data[offset : offset + count])

    def view_at(self, offset: int, count: int) -> memoryview:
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
