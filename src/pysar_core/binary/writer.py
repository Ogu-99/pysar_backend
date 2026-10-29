import struct
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Self

from pysar_core.binary.reader import Buffer, compile_struct
from pysar_core.errors import WriteError
from pysar_core.platform import ByteOrder

# TODO: documentation or else hate

@dataclass(frozen=True, slots=True)
class Slot:
    """A field reserved for values that are not yet known"""

    offset: int
    fmt: str


class Parts:
    def __init__(self, parts: Iterable[Buffer] = ()) -> None:
        self.parts = [part for part in parts if len(part)]
        self.size = sum(map(len, self.parts))

    def __len__(self) -> int:
        return self.size

    def __bytes__(self) -> bytes:
        return b"".join(self.parts)

    def cut(self, size: int) -> Self:
        kept: list[Buffer] = []
        for part in self.parts:
            if size <= 0:
                break

            kept.append(part if len(part) <= size else memoryview(part)[:size])
            size -= len(part)

        return type(self)(kept)


def view_of(data: Buffer | Parts) -> memoryview:
    if isinstance(data, Parts):
        data = data.parts[0] if len(data.parts) == 1 else bytes(data)

    return memoryview(data)


class BinaryWriter:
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
        self.data += data

    def attach(self, data: Buffer | Parts) -> None:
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
            raise WriteError(f"{value} doesn't fit into 24 bits")

        self.write(value.to_bytes(3, self.byte_order.int_order))

    def u32(self, value: int) -> None:
        self.pack("I", value)

    def s32(self, value: int) -> None:
        self.pack("i", value)

    def f32(self, value: float) -> None:
        self.pack("f", value)

    def cstring(self, text: str, encoding: str = "ascii") -> None:
        try:
            encoded = text.encode(encoding)
        except UnicodeEncodeError:
            raise WriteError(f"{text!r} can't be written as {encoding}") from None

        if b"\0" in encoded:
            message = f"{text!r} contains a zero byte when encoded as {encoding}"
            raise WriteError(message)

        self.write(encoded + b"\0")

    #
    # Fields filled in later
    #

    def reserve(self, fmt: str) -> Slot:
        slot = Slot(self.pos, fmt)
        self.zeros(self._struct(fmt).size)
        return slot

    def fill(self, slot: Slot, *values: Any) -> None:
        packed = self._pack(slot.fmt, values, slot.offset)
        self.write_at(slot.offset, packed)

    def write_at(self, offset: int, data: Buffer) -> None:
        if offset < 0:
            raise ValueError(f"Can't overwrite bytes at the negative offset {offset}")

        start, written = self._written_at(offset)
        end = offset - start + len(data)
        if offset < start or end > len(written):
            message = f"Can't overwrite 0x{len(data):X} bytes at 0x{offset:X}"
            raise ValueError(f"{message}, of 0x{self.pos:X} written or attached")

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
            message = f"Can't write {values} as {fmt!r} at 0x{offset:X}: {error}"
            raise WriteError(message) from None
