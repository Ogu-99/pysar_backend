import enum
import struct
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field

from pysar_core.binary import BinaryReader, Buffer, align_up
from pysar_core.binary.structs import Struct, size_of, u8, u16, u32
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.platform import ByteOrder

# What the strings are encoded in
ENCODING = "cp932"
PADDING = b"@"
ALIGNMENT = 0x20
# Strings embedded in an entry take this many bytes.
EMBEDDED_STRING_SIZE = 32
HASH_FACTOR = 31
U32 = 0xFFFFFFFF
BYTE = 0x100
SIGNED_BYTE = 0x80

KNOWN_NAMES: tuple[str, ...] = (
    # BgmParam
    "SoundIdName",
    "Volume",
    # MultiBgmInfo
    "MultiBgmName",
    "BgmName",
    "StreamName",
    "BeatRatio",
    "IntoBeat",
    "LoopBeat",
    "LoopStartSample",
    "LoopEndSample",
    # StageBgmInfo and ScenarioBgmInfo
    "StageName",
    *(f"ChangeBgmIdName{index}" for index in range(6)),
    *(f"ChangeBgmState{index}" for index in range(6)),
    "ScenarioNo",
    "BgmIdName",
    "StartType",
    "StartFrame",
    "IsPrepare",
    # SoundIdToInstList
    "SoundId",
    "BankProgNoName",
    "BankProgNo",
    # ActionSound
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


#
# Structs
#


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


#
# Reading
#


def read(data: Buffer) -> Bcsv:
    reader = BinaryReader(data, ByteOrder.BIG)
    if reader.size < HEADER_SIZE:
        raise FormatError("The BCSV is shorter than its header")

    header = BcsvHeader.read(reader, 0)
    fields_end = HEADER_SIZE + header.field_count * FIELD_SIZE
    entries_end = header.entry_data_offset + header.entry_count * header.entry_size
    if header.entry_data_offset < fields_end or entries_end > reader.size:
        raise FormatError("The BCSV's entries aren't where its header says")

    fields = [
        BcsvField.read(reader, HEADER_SIZE + index * FIELD_SIZE)
        for index in range(header.field_count)
    ]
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
            raise FormatError(f"BCSV entry {index} has invalid text.") from error
        table.rows.append(values)

    return table


def _check_field(each: BcsvField, entry_size: int) -> None:
    try:
        kind = each.kind
    except ValueError:
        raise UnsupportedError(f"BCSV fields of type {each.data_type} aren't supported") from None

    if each.offset + kind.size > entry_size:
        raise FormatError(f"The BCSV field {each.name} lies outside its entries")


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
        raise FormatError("A string of the BCSV lies past its end")

    end = bytes(reader.view_at(offset, reader.size - offset)).find(b"\0")
    if end < 0:
        raise FormatError("A string of the BCSV doesn't end")

    return reader.bytes_at(offset, end).decode(ENCODING)


#
# Writing
#


def write(table: Bcsv) -> bytes:
    entry_size = table.entry_size
    for each in table.fields:
        _check_field(each, entry_size)

    pool = _Pool()
    entries = []
    for index, row in enumerate(table.rows):
        if len(row) != len(table.fields):
            raise WriteError(f"Entry {index} of the BCSV doesn't have a value per field")

        stored = table.stored[index] if index < len(table.stored) else b""
        entry = bytearray(stored[:entry_size].ljust(entry_size, b"\0"))
        for each, value in zip(table.fields, row, strict=True):
            try:
                _place(entry, each, value, pool)
            except UnicodeEncodeError as error:
                raise WriteError(f"Invalid {ENCODING} text in {each.name!r}.") from error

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
            raise WriteError(f"The BCSV field {each.name} holds numbers")

        entry[place : place + 4] = struct.pack(">f", value)
        return

    if kind in (FieldType.STRING, FieldType.STRING_OFFSET):
        if not isinstance(value, str):
            raise WriteError(f"The BCSV field {each.name} holds text")

        if "\0" in value:
            raise WriteError(f"BCSV field {each.name!r} cannot contain a null byte.")

        if kind is FieldType.STRING:
            entry[place : place + EMBEDDED_STRING_SIZE] = _embedded(each, value)
        else:
            entry[place : place + 4] = pool.offset(value).to_bytes(4, "big")
        return

    if not isinstance(value, int) or isinstance(value, bool):
        raise WriteError(f"The BCSV field {each.name} holds whole numbers")

    size = kind.size
    bits = size * 8
    full = (1 << bits) - 1
    mask = each.mask & full
    signed = mask == full and each.shift == 0
    lowest = -(1 << (bits - 1)) if signed else 0
    highest = (1 << (bits - 1)) - 1 if signed else mask >> each.shift
    if not lowest <= value <= highest:
        raise WriteError(f"{value} doesn't fit the BCSV field {each.name}")

    if not signed and (value << each.shift) & ~mask:
        raise WriteError(f"{value} doesn't fit the BCSV field {each.name}")

    raw = int.from_bytes(entry[place : place + size], "big")
    raw = (raw & ~mask) | (((value & full) << each.shift) & mask)
    entry[place : place + size] = raw.to_bytes(size, "big")


def _embedded(each: BcsvField, value: str) -> bytes:
    encoded = value.encode(ENCODING)
    if len(encoded) >= EMBEDDED_STRING_SIZE:
        raise WriteError(f"{value!r} is too long for the BCSV field {each.name}")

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
