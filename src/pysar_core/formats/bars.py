"""Read and write Nintendo BARS resource bundles.

read() pairs AMTA metadata with embedded audio files. write() preserves shared payloads and supported version metadata.
Layouts that cannot be reproduced are rejected before editing.
"""

import zlib
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Annotated, NamedTuple

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, align_up
from pysar_core.binary.structs import Count, Number, Struct, offset_of, size_of, u16, u32
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.platform import ByteOrder

MAGIC = b"BARS"
VERSION = 0x0101
SWITCH_VERSION = 0x0102
NO_FILE = 0xFFFFFFFF
FILE_ALIGNMENT = 0x40
HASH_SIZE = 4
AMTA_MAGIC = b"AMTA"
AMTA_RELATIVE_NAME_VERSION = 0x0500
AMTA_NAME_REFERENCE_OFFSET = 0x24
STRG_MAGIC = b"STRG"
NAME_ENCODING = "utf-8"

FILE_SIZE_OFFSET = 0x0C


class _Header(Struct):
    magic: Annotated[bytes, Number("4s")] = MAGIC
    file_size: u32 = 0
    byte_order_mark: u16 = 0xFEFF
    version: u16 = VERSION
    entry_count: u32 = 0


class _EntryOffsets(Struct):
    amta_offset: u32 = 0
    file_offset: u32 = NO_FILE


class _AmtaHeader(Struct):
    magic: Annotated[bytes, Number("4s")] = AMTA_MAGIC
    byte_order_mark: u16 = 0xFEFF
    version: u16 = 0
    file_size: u32 = 0


class _AmtaSections(Struct):
    data_offset: u32 = 0
    marker_offset: u32 = 0
    extension_offset: u32 = 0
    string_table_offset: u32 = 0


class _StringTableHeader(Struct):
    magic: Annotated[bytes, Number("4s")] = STRG_MAGIC
    body_size: u32 = 0


class _AdditionalNameHashes(Struct):
    count = Count(u32, "values")
    values: list[u32] = field(default_factory=list)


HEADER_SIZE = size_of(_Header)
BOM_OFFSET = offset_of(_Header, "byte_order_mark")
ENTRY_SIZE = size_of(_EntryOffsets)
AMTA_HEADER_SIZE = size_of(_AmtaHeader)
AMTA_BOM_OFFSET = offset_of(_AmtaHeader, "byte_order_mark")
STRG_HEADER_SIZE = size_of(_StringTableHeader)


@dataclass(slots=True)
class BarsEntry:
    name: str
    amta: bytes | memoryview
    file: bytes | memoryview | None = None


@dataclass(slots=True)
class Bars:
    entries: list[BarsEntry] = field(default_factory=list)
    byte_order: ByteOrder = ByteOrder.BIG
    version: int = VERSION
    additional_name_hashes: list[int] = field(default_factory=list)
    trailer: bytes = b""

    def find(self, name: str) -> BarsEntry | None:
        return next((entry for entry in self.entries if entry.name == name), None)


def is_bars(data: Buffer) -> bool:
    bom = bytes(data[BOM_OFFSET : BOM_OFFSET + 2])
    return bytes(data[: len(MAGIC)]) == MAGIC and bom in (ByteOrder.BIG.bom, ByteOrder.LITTLE.bom)


def name_hash(name: str) -> int:
    if "\0" in name:
        raise WriteError(f"bars entry name contains a NUL character: {name!r}")
    try:
        return zlib.crc32(name.encode(NAME_ENCODING))
    except UnicodeEncodeError as error:
        raise WriteError(f"bars entry name {name!r} cannot be encoded as UTF-8") from error


def read(data: Buffer) -> Bars:
    reader, header, trailer = _read_header(data)
    hashes, offsets, additional_hashes, metadata_start = _read_tables(reader, header)

    files = _read_files(reader, offsets, metadata_start)

    metadata_end = min(files, default=reader.size)
    metadata = BinaryReader(reader.view_at(0, metadata_end), reader.byte_order)

    entries = []
    for location, stored_hash in zip(offsets, hashes, strict=True):
        if location.amta_offset < metadata_start:
            raise FormatError("an AMTA points into the BARS tables", offset=location.amta_offset, code="bad-layout")

        amta = _read_amta(metadata, location.amta_offset)
        name = amta_name(amta)

        expected_hash = name_hash(name)
        if expected_hash != stored_hash:
            raise UnsupportedError(f"bars entry {name!r} has hash 0x{stored_hash:08X} (expected 0x{expected_hash:08X})")

        entries.append(BarsEntry(name, amta, files.get(location.file_offset)))

    layout = _layout(entries, metadata_start)
    if layout.entry_offsets != offsets:
        raise UnsupportedError("bars offsets require ordered AMTA records followed by 0x40-aligned audio files")

    if layout.size != reader.size:
        raise UnsupportedError(
            f"bars entries account for {layout.size} bytes but the declared file contains {reader.size} bytes"
        )

    _check_padding(reader, layout.amta_end, files)
    return Bars(entries, reader.byte_order, header.version, additional_hashes, trailer)


def _read_header(data: Buffer) -> tuple[BinaryReader, _Header, bytes]:
    if not is_bars(data):
        raise FormatError(
            "not a BARS resource: missing signature or byte-order mark", code="bad-magic", where="the file header"
        )

    reader = BinaryReader(data)
    reader.byte_order = reader.byte_order_at(BOM_OFFSET)
    header = _Header.read(reader, 0)

    if header.version not in (VERSION, SWITCH_VERSION):
        raise UnsupportedError(
            f"bars of version 0x{header.version:04X} aren't supported", code="unknown-version", where="the file header"
        )

    if header.file_size < HEADER_SIZE:
        raise FormatError("the BARS declared size cannot hold its header", code="bad-layout", where="the file header")

    if header.file_size != reader.size and header.version != SWITCH_VERSION:
        raise FormatError(
            f"the BARS says it's {header.file_size} bytes, but has {reader.size}",
            code="truncated" if header.file_size > reader.size else "bad-layout",
            where="the file header",
        )

    bounded = reader.view_at(0, header.file_size)
    trailer = reader.bytes_at(header.file_size, reader.size - header.file_size)

    if any(trailer):
        raise UnsupportedError("bars has nonzero data after its declared size", code="bad-value")

    return BinaryReader(bounded, reader.byte_order), header, trailer


def _read_tables(reader: BinaryReader, header: _Header) -> tuple[list[int], list[_EntryOffsets], list[int], int]:
    count = header.entry_count
    reader.check(HEADER_SIZE, count * (HASH_SIZE + ENTRY_SIZE))

    hashes = [reader.u32_at(HEADER_SIZE + index * HASH_SIZE) for index in range(count)]
    if any(left > right for left, right in pairwise(hashes)):
        raise UnsupportedError("bars entry-name hashes are not sorted in ascending order", offset=HEADER_SIZE)

    first_entry = HEADER_SIZE + count * HASH_SIZE
    offsets = [_EntryOffsets.read(reader, first_entry + index * ENTRY_SIZE) for index in range(count)]

    tables_end = first_entry + count * ENTRY_SIZE
    additional_hashes = []

    if header.version == SWITCH_VERSION:
        first_amta = min((entry.amta_offset for entry in offsets), default=reader.size)

        table_reader = BinaryReader(reader.view_at(0, first_amta), reader.byte_order)
        additional_hashes = _AdditionalNameHashes.read(table_reader, tables_end).values

        tables_end += HASH_SIZE * (1 + len(additional_hashes))

    return hashes, offsets, additional_hashes, tables_end


def _read_files(reader: BinaryReader, offsets: list[_EntryOffsets], tables_end: int) -> dict[int, memoryview]:
    starts = sorted({entry.file_offset for entry in offsets if entry.file_offset != NO_FILE})

    files = {}
    for start, end in pairwise([*starts, reader.size]):
        if start < tables_end:
            raise FormatError("a BARS file points into its tables", offset=start, code="bad-layout")

        span = reader.view_at(start, end - start)
        size = _audio_file_size(span)
        files[start] = span[:size]

    return files


def _audio_file_size(data: Buffer) -> int:
    reader = BinaryReader(data)
    if reader.bytes_at(0, 4) == b"BWAV":
        return reader.size

    reader.byte_order = reader.byte_order_at(4)
    size = reader.u32_at(FILE_SIZE_OFFSET)

    if size < FILE_SIZE_OFFSET + 4:
        raise FormatError("a BARS audio file's declared size cannot hold its header", code="bad-layout")

    reader.check(0, size)
    return size


def _read_amta(reader: BinaryReader, start: int) -> memoryview:
    header_reader = BinaryReader(reader.view_at(start, AMTA_HEADER_SIZE))
    header_reader.byte_order = header_reader.byte_order_at(AMTA_BOM_OFFSET)
    header = _AmtaHeader.read(header_reader, 0)

    if header.magic != AMTA_MAGIC:
        raise FormatError("bars metadata offset does not point to AMTA", offset=start, code="bad-magic")

    return reader.view_at(start, header.file_size)


def amta_name(amta: Buffer) -> str:
    reader = BinaryReader(amta)
    reader.byte_order = reader.byte_order_at(AMTA_BOM_OFFSET)
    header = _AmtaHeader.read(reader, 0)

    if header.magic != AMTA_MAGIC:
        raise FormatError("amta metadata is missing its AMTA signature", code="bad-magic")

    if header.file_size != reader.size:
        raise FormatError(
            f"the AMTA says it's {header.file_size} bytes, but has {reader.size}",
            code="truncated" if header.file_size > reader.size else "bad-layout",
        )

    if header.version == AMTA_RELATIVE_NAME_VERSION:
        name_offset = AMTA_NAME_REFERENCE_OFFSET + reader.u32_at(AMTA_NAME_REFERENCE_OFFSET)

        if name_offset < AMTA_NAME_REFERENCE_OFFSET + 4:
            raise FormatError("the AMTA name points into its reference field", offset=name_offset, code="bad-layout")

        return reader.cstring_at(name_offset, NAME_ENCODING)

    sections = _AmtaSections.read(reader, AMTA_HEADER_SIZE)
    strings = sections.string_table_offset
    if strings < AMTA_HEADER_SIZE + size_of(_AmtaSections):
        raise FormatError("an AMTA string table points into its header", offset=strings, code="bad-layout")

    string_table = _StringTableHeader.read(reader, strings)
    if string_table.magic != STRG_MAGIC:
        raise FormatError("amta name-table offset does not point to STRG", offset=strings, code="bad-magic")

    body = strings + STRG_HEADER_SIZE
    reader.check(body, string_table.body_size)

    names = BinaryReader(reader.view_at(0, body + string_table.body_size), reader.byte_order)
    return names.cstring_at(body, NAME_ENCODING)


def _check_padding(reader: BinaryReader, amta_end: int, files: dict[int, memoryview]) -> None:
    position = amta_end
    for start, file in sorted(files.items()):
        if any(reader.view_at(position, start - position)):
            raise UnsupportedError(
                "nonzero BARS alignment padding cannot be preserved", offset=position, code="bad-value"
            )

        position = start + len(file)


def write(bars: Bars) -> bytes:
    _check_write_settings(bars)
    additional_hashes = b""

    if bars.version == SWITCH_VERSION:
        additional_hashes = _AdditionalNameHashes(bars.additional_name_hashes).to_bytes(byte_order=bars.byte_order)

    entries = sorted(bars.entries, key=lambda entry: name_hash(entry.name))
    _check_entries(entries)

    metadata_start = HEADER_SIZE + len(entries) * (HASH_SIZE + ENTRY_SIZE) + len(additional_hashes)
    layout = _layout(entries, metadata_start)

    writer = BinaryWriter(bars.byte_order)
    _Header(file_size=layout.size, version=bars.version, entry_count=len(entries)).write(writer)

    for entry in entries:
        writer.pack("I", name_hash(entry.name))

    for location in layout.entry_offsets:
        location.write(writer)
    writer.write(additional_hashes)

    for entry in entries:
        writer.write(entry.amta)

    for file in layout.files.values():
        writer.zeros(file.offset - writer.pos)
        writer.write(file.data)

    return writer.getvalue() + bars.trailer


def _check_write_settings(bars: Bars) -> None:
    if bars.version not in (VERSION, SWITCH_VERSION):
        raise WriteError(f"bars version 0x{bars.version:04X} isn't supported")

    if any(bars.trailer) or (bars.trailer and bars.version != SWITCH_VERSION):
        raise WriteError("only BARS version 1.2 supports zero padding after its declared size")

    if bars.version != SWITCH_VERSION and bars.additional_name_hashes:
        raise WriteError("bars version 1.1 cannot store an additional name-hash table")


def _check_entries(entries: list[BarsEntry]) -> None:
    checked_files: set[int] = set()
    for entry in entries:
        try:
            stored_name = amta_name(entry.amta)
            if entry.file is not None and id(entry.file) not in checked_files:
                if _audio_file_size(entry.file) != len(entry.file):
                    raise FormatError("the audio file has bytes after its declared size")

                checked_files.add(id(entry.file))
        except FormatError as error:
            raise WriteError(f"cannot write BARS entry {entry.name!r}") from error

        if stored_name != entry.name:
            raise WriteError(f"bars entry {entry.name!r} has an AMTA naming {stored_name!r}")


class _PlacedFile(NamedTuple):
    data: bytes | memoryview
    offset: int


class _Layout(NamedTuple):
    entry_offsets: list[_EntryOffsets]
    amta_end: int
    files: dict[int, _PlacedFile]
    size: int


def _layout(entries: list[BarsEntry], metadata_start: int) -> _Layout:
    position = metadata_start
    amta_starts = []

    for entry in entries:
        amta_starts.append(position)
        position += len(entry.amta)

    amta_end = position
    files: dict[int, _PlacedFile] = {}

    for entry in entries:
        file = entry.file
        if file is None or id(file) in files:
            continue
        position = align_up(position, FILE_ALIGNMENT)
        files[id(file)] = _PlacedFile(file, position)
        position += len(file)

    offsets = [
        _EntryOffsets(amta_start, NO_FILE if entry.file is None else files[id(entry.file)].offset)
        for entry, amta_start in zip(entries, amta_starts, strict=True)
    ]

    return _Layout(offsets, amta_end, files, position)
