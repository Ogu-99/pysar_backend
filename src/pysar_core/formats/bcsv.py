"""Read and write packed BCSV game tables.

Bcsv keeps field masks and storage offsets alongside row values. read() decodes text with Windows code page 932.
layout_fields() assigns field storage for newly created tables before write().
"""

import enum
import struct
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field

from pysar_core.binary import BinaryReader, Buffer, align_up
from pysar_core.binary.structs import Struct, size_of, u8, u16, u32
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.platform import ByteOrder

ENCODING = "cp932"
PADDING = b"@"
ALIGNMENT = 0x20
EMBEDDED_STRING_SIZE = 32
HASH_FACTOR = 31
U32 = 0xFFFFFFFF
BYTE = 0x100
SIGNED_BYTE = 0x80

KNOWN_NAMES: tuple[str, ...] = (
    "SoundIdName",
    "Volume",
    "MultiBgmName",
    "BgmName",
    "StreamName",
    "BeatRatio",
    "IntoBeat",
    "LoopBeat",
    "LoopStartSample",
    "LoopEndSample",
    "StageName",
    *(f"ChangeBgmIdName{index}" for index in range(6)),
    *(f"ChangeBgmState{index}" for index in range(6)),
    "ScenarioNo",
    "BgmIdName",
    "StartType",
    "StartFrame",
    "IsPrepare",
    "SoundId",
    "BankProgNoName",
    "BankProgNo",
    "ObjName",
    "TriggerName",
    "SoundLabel",
    "JointName",
    *(f"PitchChangeArg{index}" for index in range(1, 5)),
    *(f"VolumeChangeArg{index}" for index in range(1, 5)),
    "EndFrame",
    "TriggerType",
    "SoundType",
    "PitchChangeType",
    "VolumeChangeType",
)


class FieldType(enum.IntEnum):
    LONG = 0

    STRING = 1
    FLOAT = 2
    LONG_2 = 3
    SHORT = 4
    CHAR = 5
    STRING_OFFSET = 6

    @property
    def size(self) -> int:
        return _SIZES[self]


_SIZES = {
    FieldType.LONG: 4,
    FieldType.STRING: EMBEDDED_STRING_SIZE,
    FieldType.FLOAT: 4,
    FieldType.LONG_2: 4,
    FieldType.SHORT: 2,
    FieldType.CHAR: 1,
    FieldType.STRING_OFFSET: 4,
}
_INTEGERS = {FieldType.LONG, FieldType.LONG_2, FieldType.SHORT, FieldType.CHAR}

PLACE_ORDER = (
    FieldType.STRING,
    FieldType.FLOAT,
    FieldType.LONG,
    FieldType.LONG_2,
    FieldType.SHORT,
    FieldType.CHAR,
    FieldType.STRING_OFFSET,
)

Value = int | float | str


class BcsvHeader(Struct, size=0x10):
    entry_count: u32 = 0
    field_count: u32 = 0
    entry_data_offset: u32 = 0
    entry_size: u32 = 0


class BcsvField(Struct, size=0x0C):
    name_hash: u32 = 0
    mask: u32 = U32
    offset: u16 = 0
    shift: u8 = 0
    data_type: u8 = FieldType.LONG

    @property
    def name(self) -> str:
        return field_name(self.name_hash)

    @property
    def kind(self) -> FieldType:
        return FieldType(self.data_type)


HEADER_SIZE = size_of(BcsvHeader)
FIELD_SIZE = size_of(BcsvField)


@dataclass(slots=True)
class Bcsv:
    fields: list[BcsvField] = field(default_factory=list)
    rows: list[list[Value]] = field(default_factory=list)
    entry_size: int = 0
    stored: list[bytes] = field(default_factory=list)

    @property
    def names(self) -> list[str]:
        return [each.name for each in self.fields]

    def column(self, name: str) -> int | None:
        wanted = name_hash(name)
        for index, each in enumerate(self.fields):
            if each.name_hash == wanted or each.name == name:
                return index

        return None

    def records(self) -> Iterator[dict[str, Value]]:
        names = self.names
        for row in self.rows:
            yield dict(zip(names, row, strict=True))


def name_hash(name: str) -> int:
    if name.startswith("[") and name.endswith("]"):
        return int(name[1:-1], 16)

    value = 0
    for byte in name.encode(ENCODING):
        signed = byte - BYTE if byte >= SIGNED_BYTE else byte
        value = (value * HASH_FACTOR + signed) & U32

    return value


_KNOWN = {name_hash(name): name for name in KNOWN_NAMES}


def field_name(hash_value: int, known: Mapping[int, str] = _KNOWN) -> str:
    return known.get(hash_value, f"[{hash_value:08X}]")


def read(data: Buffer) -> Bcsv:
    reader = BinaryReader(data, ByteOrder.BIG)
    if reader.size < HEADER_SIZE:
        raise FormatError(f"bcsv header needs {HEADER_SIZE} bytes, got {reader.size}", code="truncated")

    header = BcsvHeader.read(reader, 0)
    fields_end = HEADER_SIZE + header.field_count * FIELD_SIZE
    entries_end = header.entry_data_offset + header.entry_count * header.entry_size
    if header.entry_data_offset < fields_end or entries_end > reader.size:
        raise FormatError(
            f"bcsv entries {header.entry_data_offset}..{entries_end} exceed their region {fields_end}..{reader.size}",
            code="bad-layout" if header.entry_data_offset < fields_end else "bad-offset",
        )

    fields = [BcsvField.read(reader, HEADER_SIZE + index * FIELD_SIZE) for index in range(header.field_count)]
    for each in fields:
        _check_field(each, header.entry_size)

    table = Bcsv(fields, entry_size=header.entry_size)
    for index in range(header.entry_count):
        start = header.entry_data_offset + index * header.entry_size
        entry = reader.bytes_at(start, header.entry_size)
        table.stored.append(entry)
        try:
            values = [_value(each, entry, reader, entries_end) for each in fields]
        except UnicodeDecodeError as error:
            raise FormatError(f"bcsv entry {index} has invalid text", code="bad-string") from error
        table.rows.append(values)

    return table


def _check_field(each: BcsvField, entry_size: int) -> None:
    try:
        kind = each.kind
    except ValueError as error:
        raise UnsupportedError(f"bcsv fields of type {each.data_type} aren't supported") from error

    if each.offset + kind.size > entry_size:
        raise FormatError(
            f"bcsv field {each.name!r} ends at {each.offset + kind.size}, entry size is {entry_size}", code="bad-layout"
        )


def _value(each: BcsvField, entry: bytes, reader: BinaryReader, pool: int) -> Value:
    kind = each.kind
    place = each.offset
    if kind is FieldType.FLOAT:
        value: float = struct.unpack_from(">f", entry, place)[0]
        return value

    if kind is FieldType.STRING:
        stored = entry[place : place + EMBEDDED_STRING_SIZE]
        return stored.split(b"\0", 1)[0].decode(ENCODING)

    raw = int.from_bytes(entry[place : place + kind.size], "big")
    if kind is FieldType.STRING_OFFSET:
        return _string(reader, pool + raw)

    return _decoded(each, raw)


def _decoded(each: BcsvField, raw: int) -> int:
    bits = each.kind.size * 8
    full = (1 << bits) - 1
    value = (raw & each.mask & full) >> each.shift
    if each.mask & full == full and each.shift == 0 and value >> (bits - 1):
        value -= 1 << bits

    return value


def _string(reader: BinaryReader, offset: int) -> str:
    if offset >= reader.size:
        raise FormatError(f"bcsv string offset {offset} is outside the {reader.size}-byte file", code="bad-offset")

    end = bytes(reader.view_at(offset, reader.size - offset)).find(b"\0")
    if end < 0:
        raise FormatError(f"bcsv string at 0x{offset:X} has no null terminator", code="bad-string")

    return reader.bytes_at(offset, end).decode(ENCODING)


def write(table: Bcsv) -> bytes:
    entry_size = table.entry_size
    for each in table.fields:
        _check_field(each, entry_size)

    pool = _Pool()
    entries = []
    for index, row in enumerate(table.rows):
        if len(row) != len(table.fields):
            raise WriteError(f"bcsv entry {index} has {len(row)} values, expected {len(table.fields)} fields")

        stored = table.stored[index] if index < len(table.stored) else b""
        entry = bytearray(stored[:entry_size].ljust(entry_size, b"\0"))
        for each, value in zip(table.fields, row, strict=True):
            try:
                _place(entry, each, value, pool)
            except UnicodeEncodeError as error:
                raise WriteError(f"cannot encode field {each.name!r} using {ENCODING}") from error

        entries.append(bytes(entry))

    data_offset = HEADER_SIZE + len(table.fields) * FIELD_SIZE
    header = BcsvHeader(len(table.rows), len(table.fields), data_offset, entry_size)
    parts = [header.to_bytes(), *(each.to_bytes() for each in table.fields)]
    data = b"".join([*parts, *entries, pool.data()])
    return data + PADDING * (align_up(len(data), ALIGNMENT) - len(data))


def _place(entry: bytearray, each: BcsvField, value: Value, pool: "_Pool") -> None:
    kind, place = each.kind, each.offset
    if kind is FieldType.FLOAT:
        if not isinstance(value, int | float):
            raise WriteError(f"bcsv field {each.name!r} requires a number, got {value!r}")

        entry[place : place + 4] = struct.pack(">f", value)
        return

    if kind in (FieldType.STRING, FieldType.STRING_OFFSET):
        if not isinstance(value, str):
            raise WriteError(f"bcsv field {each.name!r} requires text, got {value!r}")

        if "\0" in value:
            raise WriteError(f"bcsv field {each.name!r} contains a null byte: {value!r}")

        if kind is FieldType.STRING:
            entry[place : place + EMBEDDED_STRING_SIZE] = _embedded(each, value)
        else:
            entry[place : place + 4] = pool.offset(value).to_bytes(4, "big")
        return

    if not isinstance(value, int) or isinstance(value, bool):
        raise WriteError(f"bcsv field {each.name!r} requires an integer, got {value!r}")

    size = kind.size
    bits = size * 8
    full = (1 << bits) - 1
    mask = each.mask & full
    signed = mask == full and each.shift == 0
    lowest = -(1 << (bits - 1)) if signed else 0
    highest = (1 << (bits - 1)) - 1 if signed else mask >> each.shift
    if not lowest <= value <= highest:
        raise WriteError(f"value {value!r} is outside the range of BCSV field {each.name!r}")

    if not signed and (value << each.shift) & ~mask:
        raise WriteError(f"value {value!r} is outside the range of BCSV field {each.name!r}")

    raw = int.from_bytes(entry[place : place + size], "big")
    raw = (raw & ~mask) | (((value & full) << each.shift) & mask)
    entry[place : place + size] = raw.to_bytes(size, "big")


def _embedded(each: BcsvField, value: str) -> bytes:
    encoded = value.encode(ENCODING)
    if len(encoded) >= EMBEDDED_STRING_SIZE:
        raise WriteError(
            f"bcsv field {each.name!r} allows fewer than {EMBEDDED_STRING_SIZE} encoded bytes, got {value!r}"
        )

    return encoded.ljust(EMBEDDED_STRING_SIZE, b"\0")


class _Pool:
    def __init__(self) -> None:
        self._offsets: dict[str, int] = {}
        self._parts: list[bytes] = []
        self._size = 0

    def offset(self, value: str) -> int:
        found = self._offsets.get(value)
        if found is not None:
            return found

        encoded = value.encode(ENCODING) + b"\0"
        self._offsets[value] = self._size
        self._parts.append(encoded)
        self._size += len(encoded)
        return self._offsets[value]

    def data(self) -> bytes:
        return b"".join(self._parts)


def layout_fields(named: Sequence[tuple[str, FieldType]]) -> tuple[list[BcsvField], int]:
    fields = [BcsvField(name_hash(name), _full_mask(kind), 0, 0, kind) for name, kind in named]
    place = 0
    for kind in PLACE_ORDER:
        for each in fields:
            if each.kind is kind:
                each.offset = place
                place += kind.size

    return fields, align_up(place, 4)


def _full_mask(kind: FieldType) -> int:
    return (1 << min(kind.size, 4) * 8) - 1


def is_integer(each: BcsvField) -> bool:
    return each.kind in _INTEGERS
