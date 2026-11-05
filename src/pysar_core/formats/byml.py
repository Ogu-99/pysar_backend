"""Read binary YAML documents used by Nintendo games.

read() returns decoded containers with byte-order and version metadata. Binary nodes keep their payload bytes.
The reader rejects cyclic references and bounds nesting before descending into containers.
"""

from dataclasses import dataclass
from typing import TypeAlias, cast

from pysar_core.binary import BinaryReader, Buffer, align_up
from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.platform import ByteOrder


@dataclass(frozen=True, slots=True)
class Binary:
    data: bytes
    parameter: int | None = None


Value: TypeAlias = bool | int | float | str | Binary | list["Value"] | dict[str, "Value"] | None


@dataclass(frozen=True, slots=True)
class Byml:
    root: Value
    version: int
    byte_order: ByteOrder


def read(data: Buffer) -> Byml:
    reader = _Reader(data)
    return Byml(reader.root(), reader.version, reader.reader.byte_order)


class _Reader:
    def __init__(self, data: Buffer) -> None:
        self.reader = BinaryReader(data)
        magic = self.reader.bytes_at(0, 2)
        if magic not in (b"BY", b"YB"):
            raise FormatError(f"byml magic must be b'BY' or b'YB', got {magic!r}")

        self.reader.byte_order = ByteOrder.BIG if magic == b"BY" else ByteOrder.LITTLE
        self.version = cast(int, self.reader.unpack_at(2, "H")[0])

        if not 1 <= self.version <= 7:
            raise UnsupportedError(f"byml version {self.version} is not supported")

        self.reader.check(0, 16)
        self.keys = self.read_string_table(self.reader.u32_at(4))
        self.strings = self.read_string_table(self.reader.u32_at(8))
        self.containers: dict[int, Value] = {}
        self.active: set[int] = set()
        self.remaining_values = 1_000_000

    def node_count(self, offset: int) -> int:
        return int.from_bytes(self.reader.bytes_at(offset + 1, 3), self.reader.byte_order.int_order)

    def read_string_table(self, offset: int) -> list[str]:
        if not offset:
            return []
        reader = self.reader

        if reader.bytes_at(offset, 1)[0] != 0xC2:
            raise FormatError("the BYML string table has the wrong node type", offset=offset)

        count = self.node_count(offset)
        reader.check(offset + 4, 4 * (count + 1))
        minimum = 4 + 4 * (count + 1)
        values = []

        for index in range(count):
            start = reader.u32_at(offset + 4 + index * 4)
            end = reader.u32_at(offset + 8 + index * 4)
            if start < minimum or end <= start:
                raise FormatError("the BYML string range overlaps its offset table or is empty", offset=offset)

            data = reader.bytes_at(offset + start, end - start)
            stop = data.find(b"\0")

            if stop < 0:
                raise FormatError("the BYML string has no terminator within its stored range", offset=offset + start)
            try:
                values.append(data[:stop].decode("utf-8"))
            except UnicodeDecodeError as error:
                raise FormatError("the BYML string cannot be decoded as UTF-8", offset=offset + start) from error

        return values

    def root(self) -> Value:
        offset = self.reader.u32_at(12)
        return self.read_container(offset, 0) if offset else None

    def string_at_index(self, table: list[str], index: int) -> str:
        if index >= len(table):
            raise FormatError(f"byml string index {index} is outside its table of {len(table)} entries")
        return table[index]

    def read_value(self, kind: int, offset: int, depth: int) -> Value:
        reader = self.reader
        raw = reader.u32_at(offset)
        if kind == 0xA0:
            return self.string_at_index(self.strings, raw)
        if kind in (0xA1, 0xA2):
            size = reader.u32_at(raw)
            parameter = reader.u32_at(raw + 4) if kind == 0xA2 else None
            return Binary(reader.bytes_at(raw + (8 if kind == 0xA2 else 4), size), parameter)
        if kind in (0xC0, 0xC1):
            if reader.bytes_at(raw, 1)[0] != kind:
                raise FormatError("the BYML container reference does not match its stored type", offset=offset)

            return self.read_container(raw, depth)
        if kind == 0xD0:
            if raw not in (0, 1):
                raise FormatError(f"byml boolean must be stored as 0 or 1, got {raw}", offset=offset)
            return bool(raw)
        if kind == 0xD1:
            return cast(int, reader.unpack_at(offset, "i")[0])
        if kind == 0xD2:
            return cast(float, reader.unpack_at(offset, "f")[0])
        if kind == 0xD3:
            return raw
        if kind in (0xD4, 0xD5, 0xD6):
            fmt = {0xD4: "q", 0xD5: "Q", 0xD6: "d"}[kind]
            return cast(int | float, reader.unpack_at(raw, fmt)[0])
        if kind == 0xFF:
            return None

        raise UnsupportedError(f"byml node type 0x{kind:02X} is not supported")

    def read_container(self, offset: int, depth: int) -> Value:
        if offset in self.active:
            raise FormatError("the BYML containers form a cycle", offset=offset)

        if depth > 128:
            raise FormatError("byml nesting exceeds the supported limit of 128 levels", offset=offset)

        if offset in self.containers:
            return self.containers[offset]

        reader = self.reader
        kind, count = reader.bytes_at(offset, 1)[0], self.node_count(offset)
        self.remaining_values -= count

        if self.remaining_values < 0:
            raise FormatError("the BYML document exceeds the supported limit of one million values")

        self.active.add(offset)
        result: Value

        if kind == 0xC0:
            values = align_up(offset + 4 + count, 4)
            reader.check(offset + 4, count)
            reader.check(values, count * 4)
            result = [
                self.read_value(reader.bytes_at(offset + 4 + i, 1)[0], values + i * 4, depth + 1) for i in range(count)
            ]
        elif kind == 0xC1:
            reader.check(offset + 4, count * 8)
            result = {}
            for i in range(count):
                entry = offset + 4 + i * 8
                index = int.from_bytes(reader.bytes_at(entry, 3), reader.byte_order.int_order)
                key = self.string_at_index(self.keys, index)
                if key in result:
                    raise FormatError(f"the BYML dictionary contains duplicate key {key!r}", offset=entry)

                result[key] = self.read_value(reader.bytes_at(entry + 3, 1)[0], entry + 4, depth + 1)
        else:
            raise UnsupportedError(f"byml container type 0x{kind:02X} is not supported")

        self.active.remove(offset)
        self.containers[offset] = result
        return result
