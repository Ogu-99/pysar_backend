"""Read and write binary YAML documents used by Nintendo games.

read() returns decoded containers with byte-order and version metadata. Binary nodes keep their payload bytes.
The reader rejects cyclic references and bounds nesting before descending into containers. Version 7 maps keyed by
name hashes come back as HashMap.

write() stores a document again. Its layout is Pysar's own, so a file read and written back holds the same values but
not always the same bytes. Read with typed=True to keep each number's stored type: unsigned and 64-bit numbers then
come back as UInt, Int64, UInt64 and Double. A game reading the file back may expect those types.

    >>> document = read(data, typed=True)
    >>> read(write(document), typed=True) == document
    True
"""

import struct
from dataclasses import dataclass, field
from typing import TypeAlias, cast

from pysar_core.binary import BinaryReader, Buffer, align_up
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.platform import ByteOrder

HASH_MAP = 0x20
WIDE_HASH_MAP = 0x21
STRING = 0xA0
BINARY = 0xA1
BINARY_WITH_PARAMETER = 0xA2
ARRAY = 0xC0
DICTIONARY = 0xC1
STRING_TABLE = 0xC2
BOOL = 0xD0
INT = 0xD1
FLOAT = 0xD2
UINT = 0xD3
INT64 = 0xD4
UINT64 = 0xD5
DOUBLE = 0xD6
NULL = 0xFF
CONTAINERS = (ARRAY, DICTIONARY, HASH_MAP, WIDE_HASH_MAP)
HASH_MAP_VERSION = 7


@dataclass(frozen=True, slots=True)
class Binary:
    data: bytes
    parameter: int | None = None


class UInt(int):
    """An unsigned 32-bit number, as typed reading returns it."""


class Int64(int):
    """A signed 64-bit number, as typed reading returns it."""


class UInt64(int):
    """An unsigned 64-bit number, as typed reading returns it."""


class Double(float):
    """A 64-bit float, as typed reading returns it."""


@dataclass(slots=True)
class HashMap:
    """A version 7 map keyed by name hashes. wide maps use 64-bit hashes.

    It isn't a dict, so code that walks string-keyed dictionaries passes it by.
    """

    values: dict[int, "Value"] = field(default_factory=dict)
    wide: bool = False


Value: TypeAlias = bool | int | float | str | Binary | list["Value"] | dict[str, "Value"] | HashMap | None


@dataclass(frozen=True, slots=True)
class Byml:
    root: Value
    version: int
    byte_order: ByteOrder


def read(data: Buffer, *, typed: bool = False) -> Byml:
    """Decode a document.

    Args:
        typed: Return unsigned and 64-bit numbers as UInt, Int64, UInt64 and Double. Otherwise they're plain int and
            float values.
    """
    reader = _Reader(data, typed)
    return Byml(reader.root(), reader.version, reader.reader.byte_order)


def key_table(data: Buffer) -> list[str]:
    """Read the dictionary key names, in the order dictionary entries refer to them."""
    return _Reader(data).keys


class _Reader:
    def __init__(self, data: Buffer, typed: bool = False) -> None:
        self.typed = typed
        self.reader = BinaryReader(data)
        magic = self.reader.bytes_at(0, 2)
        if magic not in (b"BY", b"YB"):
            raise FormatError(
                f"byml magic must be b'BY' or b'YB', got {magic!r}", code="bad-magic", where="the file header"
            )

        self.reader.byte_order = ByteOrder.BIG if magic == b"BY" else ByteOrder.LITTLE
        self.version = cast(int, self.reader.unpack_at(2, "H")[0])

        if not 1 <= self.version <= 7:
            raise UnsupportedError(
                f"byml version {self.version} is not supported", code="unknown-version", where="the file header"
            )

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
            raise FormatError("the BYML string table has the wrong node type", offset=offset, code="bad-value")

        count = self.node_count(offset)
        reader.check(offset + 4, 4 * (count + 1))
        minimum = 4 + 4 * (count + 1)
        values = []

        for index in range(count):
            start = reader.u32_at(offset + 4 + index * 4)
            end = reader.u32_at(offset + 8 + index * 4)
            if start < minimum or end <= start:
                raise FormatError(
                    "the BYML string range overlaps its offset table or is empty", offset=offset, code="bad-layout"
                )

            data = reader.bytes_at(offset + start, end - start)
            stop = data.find(b"\0")

            if stop < 0:
                raise FormatError(
                    "the BYML string has no terminator within its stored range",
                    offset=offset + start,
                    code="bad-string",
                )
            try:
                values.append(data[:stop].decode("utf-8"))
            except UnicodeDecodeError as error:
                raise FormatError(
                    "the BYML string cannot be decoded as UTF-8", offset=offset + start, code="bad-string"
                ) from error

        return values

    def root(self) -> Value:
        offset = self.reader.u32_at(12)
        return self.read_container(offset, 0) if offset else None

    def string_at_index(self, table: list[str], index: int) -> str:
        if index >= len(table):
            raise FormatError(
                f"byml string index {index} is outside its table of {len(table)} entries", code="bad-reference"
            )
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
        if kind in CONTAINERS:
            if reader.bytes_at(raw, 1)[0] != kind:
                raise FormatError(
                    "the BYML container reference does not match its stored type", offset=offset, code="bad-reference"
                )

            return self.read_container(raw, depth)
        if kind == 0xD0:
            if raw not in (0, 1):
                raise FormatError(f"byml boolean must be stored as 0 or 1, got {raw}", offset=offset, code="bad-value")
            return bool(raw)
        if kind == 0xD1:
            return cast(int, reader.unpack_at(offset, "i")[0])
        if kind == 0xD2:
            return cast(float, reader.unpack_at(offset, "f")[0])
        if kind == 0xD3:
            return UInt(raw) if self.typed else raw
        if kind in (0xD4, 0xD5, 0xD6):
            fmt = {0xD4: "q", 0xD5: "Q", 0xD6: "d"}[kind]
            number = cast(int | float, reader.unpack_at(raw, fmt)[0])
            if not self.typed:
                return number
            return Int64(number) if kind == INT64 else UInt64(number) if kind == UINT64 else Double(number)
        if kind == 0xFF:
            return None

        raise UnsupportedError(f"byml node type 0x{kind:02X} is not supported")

    def read_container(self, offset: int, depth: int) -> Value:
        if offset in self.active:
            raise FormatError("the BYML containers form a cycle", offset=offset, code="bad-offset")

        if depth > 128:
            raise FormatError(
                "byml nesting exceeds the supported limit of 128 levels", offset=offset, code="bad-offset"
            )

        if offset in self.containers:
            return self.containers[offset]

        reader = self.reader
        kind, count = reader.bytes_at(offset, 1)[0], self.node_count(offset)
        self.remaining_values -= count

        if self.remaining_values < 0:
            raise FormatError("the BYML document exceeds the supported limit of one million values", code="bad-count")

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
                    raise FormatError(
                        f"the BYML dictionary contains duplicate key {key!r}", offset=entry, code="bad-value"
                    )

                result[key] = self.read_value(reader.bytes_at(entry + 3, 1)[0], entry + 4, depth + 1)
        elif kind in (HASH_MAP, WIDE_HASH_MAP):
            result = self.read_hash_map(offset, count, depth, wide=kind == WIDE_HASH_MAP)
        else:
            raise UnsupportedError(f"byml container type 0x{kind:02X} is not supported")

        self.active.remove(offset)
        self.containers[offset] = result
        return result

    def read_hash_map(self, offset: int, count: int, depth: int, *, wide: bool) -> "HashMap":
        """Read a map's (hash, value) pairs. The value types follow the pairs, one byte each."""
        reader = self.reader
        size = 12 if wide else 8
        reader.check(offset + 4, count * (size + 1))
        types = offset + 4 + count * size
        result = HashMap(wide=wide)
        for i in range(count):
            entry = offset + 4 + i * size
            key = cast(int, reader.unpack_at(entry, "Q" if wide else "I")[0])
            if key in result.values:
                raise FormatError(f"byml hash map holds hash 0x{key:X} twice", offset=entry, code="bad-value")
            result.values[key] = self.read_value(reader.bytes_at(types + i, 1)[0], entry + size - 4, depth + 1)
        return result


def write(document: Byml) -> bytes:
    """Encode a document in its version and byte order.

    Plain ints are stored as signed 32-bit numbers and plain floats as 32-bit floats. Keys and strings are stored
    sorted, which the game's lookups need.

    Raises:
        WriteError: If a value has no BYML type, a number doesn't fit its type or the version can't store a value.
    """
    return _Writer(document).data()


class _Writer:
    def __init__(self, document: Byml) -> None:
        if not 2 <= document.version <= 7:
            raise WriteError(f"byml version {document.version} can't be written, expected 2 to 7")
        self.document = document
        self.order = document.byte_order.value
        self.int_order = document.byte_order.int_order
        keys: set[str] = set()
        strings: set[str] = set()
        _collect_strings(document.root, keys, strings)
        self.keys = _sorted_strings(keys)
        self.strings = _sorted_strings(strings)
        self.key_index = {key: index for index, key in enumerate(self.keys)}
        self.string_index = {text: index for index, text in enumerate(self.strings)}
        self.out = bytearray(16)

    def data(self) -> bytes:
        document = self.document
        root = document.root
        if root is not None and not isinstance(root, list | dict | HashMap):
            raise WriteError(f"byml root must be a container, got {type(root).__name__}")
        key_table = self.string_table(self.keys)
        string_table = self.string_table(self.strings)
        root_offset = self.container(root) if root is not None else 0
        magic = b"BY" if document.byte_order is ByteOrder.BIG else b"YB"
        self.out[:16] = magic + struct.pack(self.order + "HIII", document.version, key_table, string_table, root_offset)
        return bytes(self.out)

    def align(self) -> int:
        self.out += bytes(-len(self.out) % 4)
        return len(self.out)

    def string_table(self, values: list[str]) -> int:
        if not values:
            return 0
        start = self.align()
        encoded = [value.encode("utf-8") + bytes(1) for value in values]
        offsets = [4 + 4 * (len(values) + 1)]
        for text in encoded:
            offsets.append(offsets[-1] + len(text))
        self.out += self.node_header(STRING_TABLE, len(values))
        self.out += struct.pack(f"{self.order}{len(offsets)}I", *offsets)
        self.out += b"".join(encoded)
        return start

    def node_header(self, kind: int, count: int) -> bytes:
        if count >= 1 << 24:
            raise WriteError(f"byml container holds {count} values, more than 16,777,215")
        return bytes([kind]) + count.to_bytes(3, self.int_order)

    def container(self, value: "list[Value] | dict[str, Value] | HashMap") -> int:
        """Write a container and then everything it refers to. Returns its offset."""
        start = self.align()
        slots = []
        if isinstance(value, HashMap):
            if self.document.version < HASH_MAP_VERSION:
                raise WriteError(f"byml version {self.document.version} can't store hash maps, expected 7")
            pairs = sorted(value.values.items())
            self.out += self.node_header(WIDE_HASH_MAP if value.wide else HASH_MAP, len(pairs))
            for hashed, _ in pairs:
                self.out += _packed(self.order + ("Q" if value.wide else "I"), hashed) + bytes(4)
                slots.append(len(self.out) - 4)
            self.out += bytes(_kind_of(item) for _, item in pairs)
            items = [item for _, item in pairs]
        elif isinstance(value, dict):
            entries = sorted(value.items(), key=lambda entry: self.key_index[entry[0]])
            self.out += self.node_header(DICTIONARY, len(entries))
            for key, item in entries:
                self.out += self.key_index[key].to_bytes(3, self.int_order) + bytes([_kind_of(item)]) + bytes(4)
                slots.append(len(self.out) - 4)
            items = [item for _, item in entries]
        else:
            self.out += self.node_header(ARRAY, len(value))
            self.out += bytes(_kind_of(item) for item in value)
            self.align()
            for _ in value:
                slots.append(len(self.out))
                self.out += bytes(4)
            items = value
        for slot, item in zip(slots, items, strict=True):
            struct.pack_into(self.order + "I", self.out, slot, self.stored(item))
        return start

    def stored(self, value: "Value") -> int:
        """Return the 32-bit word a container holds for value, writing what it points to after the current end."""
        order = self.order
        if value is None:
            return 0
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, str):
            return self.string_index[value]
        if isinstance(value, Binary):
            start = self.align()
            self.out += struct.pack(order + "I", len(value.data))
            if value.parameter is not None:
                self.out += struct.pack(order + "I", value.parameter)
            self.out += value.data
            return start
        if isinstance(value, list | dict | HashMap):
            return self.container(value)
        if isinstance(value, Int64 | UInt64 | Double):
            if self.document.version < 3:
                raise WriteError(f"byml version {self.document.version} can't store 64-bit values, expected 3 or newer")
            start = self.align()
            fmt = "q" if isinstance(value, Int64) else "Q" if isinstance(value, UInt64) else "d"
            self.out += _packed(order + fmt, value)
            return start
        fmt = "f" if isinstance(value, float) else "I" if isinstance(value, UInt) else "i"
        return cast(int, struct.unpack(order + "I", _packed(order + fmt, value))[0])


def _packed(fmt: str, value: int | float) -> bytes:
    try:
        return struct.pack(fmt, value)
    except (struct.error, OverflowError) as error:
        raise WriteError(f"byml value {value!r} doesn't fit its {fmt[-1]!r} type") from error


def _kind_of(value: "Value") -> int:
    if value is None:
        return NULL
    if isinstance(value, Binary):
        return BINARY if value.parameter is None else BINARY_WITH_PARAMETER
    if isinstance(value, HashMap):
        return WIDE_HASH_MAP if value.wide else HASH_MAP
    # Checked in order, so subclasses come before the types they extend.
    for kind, base in _KINDS:
        if isinstance(value, base):
            return kind
    raise WriteError(f"byml can't store a {type(value).__name__} value")


def _collect_strings(value: "Value", keys: set[str], strings: set[str]) -> None:
    if isinstance(value, str):
        strings.add(value)
    elif isinstance(value, HashMap):
        for item in value.values.values():
            _collect_strings(item, keys, strings)
    elif isinstance(value, dict):
        for key, item in value.items():
            keys.add(key)
            _collect_strings(item, keys, strings)
    elif isinstance(value, list):
        for item in value:
            _collect_strings(item, keys, strings)


def _sorted_strings(values: set[str]) -> list[str]:
    # The game finds keys by binary search over their bytes.
    return sorted(values, key=lambda text: text.encode("utf-8"))


_KINDS: tuple[tuple[int, type], ...] = (
    (BOOL, bool),
    (STRING, str),
    (DICTIONARY, dict),
    (DOUBLE, Double),
    (FLOAT, float),
    (INT64, Int64),
    (UINT64, UInt64),
    (UINT, UInt),
    (INT, int),
    (ARRAY, list),
)
