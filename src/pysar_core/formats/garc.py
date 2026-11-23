"""Read and write Nintendo GARC file containers.

read() retains each entry's numbered subfiles and the archive alignment. write() rebuilds supported version 4 and 6
layouts. Unsupported padding or placement is rejected instead of discarded.
"""

from dataclasses import dataclass, field
from typing import Annotated

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, align_up
from pysar_core.binary.contexts import ReadContext, WriteContext
from pysar_core.binary.structs import Number, Struct, StructKind, size_of, u16, u32
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.platform import ByteOrder

MAGIC = b"CRAG"
VERSION_4 = 0x0400
VERSION_6 = 0x0600
HEADER_SIZES = {VERSION_4: 0x1C, VERSION_6: 0x24}
SECTION_COUNT = 4
# Version 4 has no alignment field and always uses four bytes. New archives use that layout by default.
VERSION_4_ALIGNMENT = 4
DEFAULT_ALIGNMENT = VERSION_4_ALIGNMENT
FATO_MAGIC = b"OTAF"
FATO_PADDING = 0xFFFF
FATB_MAGIC = b"BTAF"
FIMB_MAGIC = b"BMIF"
MAX_SUBFILES = 32
PADDING_BYTE = b"\xff"


class _Header(Struct):
    magic: Annotated[bytes, Number("4s")] = b""
    header_size: u32 = 0
    bom: Annotated[bytes, Number("2s")] = b""
    version: u16 = 0
    section_count: u32 = 0
    data_offset: u32 = 0
    file_size: u32 = 0


class _EntryTableHeader(Struct):
    magic: Annotated[bytes, Number("4s")] = b""
    size: u32 = 0
    entry_count: u16 = 0
    padding: u16 = 0


class _SubfileTableHeader(Struct):
    magic: Annotated[bytes, Number("4s")] = b""
    size: u32 = 0
    subfile_count: u32 = 0


class _DataHeader(Struct):
    magic: Annotated[bytes, Number("4s")] = b""
    header_size: u32 = 0
    data_size: u32 = 0


class _SubfileLocation(Struct):
    start: u32 = 0
    padded_end: u32 = 0
    size: u32 = 0


@dataclass(slots=True)
class GarcEntry:
    subfiles: dict[int, bytes | memoryview] = field(default_factory=dict)


@dataclass(slots=True)
class Garc:
    entries: list[GarcEntry] = field(default_factory=list)
    version: int = VERSION_6
    # Subfile offsets must be multiples of this byte count.
    alignment: int = DEFAULT_ALIGNMENT


def is_garc(data: Buffer) -> bool:
    return bytes(data[: len(MAGIC)]) == MAGIC


def read(data: Buffer) -> Garc:
    if not is_garc(data):
        raise FormatError("not a GARC: it doesn't start with CRAG", code="bad-magic", where="the file header")

    reader = BinaryReader(data, ByteOrder.LITTLE)
    header, alignment = _read_header(reader)
    offsets, subfile_reader, subfile_count = _read_tables(reader, header)
    context = ReadContext(subfile_reader, base=None)
    entries = [_read_entry(context, offset, reader, header.data_offset, alignment) for offset in offsets]

    if sum(len(entry.subfiles) for entry in entries) != subfile_count:
        raise FormatError(
            "the GARC's FATB subfile count disagrees with its entries", code="bad-count", where="the FATB"
        )

    garc = Garc(entries, header.version, alignment)
    _check_layout(reader, garc)
    return garc


def _read_header(reader: BinaryReader) -> tuple[_Header, int]:
    header = _Header.read(reader, 0)
    if header.bom != ByteOrder.LITTLE.bom:
        raise FormatError("the GARC isn't little-endian", code="bad-magic", where="the file header")

    _check_version(header.version)
    if header.header_size != HEADER_SIZES[header.version]:
        raise UnsupportedError(
            f"garc header size 0x{header.header_size:X} isn't supported", code="bad-layout", where="the file header"
        )

    if header.section_count != SECTION_COUNT:
        raise FormatError(
            f"a GARC has {SECTION_COUNT} sections, not {header.section_count}",
            code="bad-count",
            where="the file header",
        )

    if header.file_size != reader.size:
        raise FormatError(
            f"the GARC says it's {header.file_size} bytes, but has {reader.size}",
            code="truncated" if header.file_size > reader.size else "bad-layout",
            where="the file header",
        )

    reader.check(0, header.header_size)
    alignment = VERSION_4_ALIGNMENT

    if header.version == VERSION_6:
        alignment = reader.u32_at(header.header_size - 4)

    if not _is_power_of_two(alignment):
        raise FormatError(
            f"the GARC's alignment of {alignment} bytes isn't a power of two", code="bad-value", where="the file header"
        )

    return header, alignment


def _read_tables(reader: BinaryReader, header: _Header) -> tuple[list[int], BinaryReader, int]:
    entry_table = _EntryTableHeader.read(reader, header.header_size)
    if entry_table.magic != FATO_MAGIC:
        raise FormatError("the GARC lacks its FATO", code="missing-section", where="the FATO")

    entry_offsets_start = header.header_size + size_of(_EntryTableHeader)

    if entry_table.size < size_of(_EntryTableHeader) + 4 * entry_table.entry_count:
        raise FormatError("the GARC's FATO is too small for its entry offsets", code="bad-count", where="the FATO")

    reader.check(header.header_size, entry_table.size)

    subfile_table_start = header.header_size + entry_table.size
    subfile_table = _SubfileTableHeader.read(reader, subfile_table_start)

    if subfile_table.magic != FATB_MAGIC:
        raise FormatError("the GARC lacks its FATB", code="missing-section", where="the FATB")

    if subfile_table.size < size_of(_SubfileTableHeader):
        raise FormatError("the GARC's FATB is smaller than its header", code="bad-layout", where="the FATB")

    reader.check(subfile_table_start, subfile_table.size)

    data_header_start = subfile_table_start + subfile_table.size
    _check_data_header(reader, data_header_start, header)
    offsets = reader.unpack_records_at(entry_offsets_start, "I", entry_table.entry_count)

    first_entry = subfile_table_start + size_of(_SubfileTableHeader)
    subfile_data = reader.view_at(0, data_header_start)

    return (
        [first_entry + offset for (offset,) in offsets],
        BinaryReader(subfile_data, ByteOrder.LITTLE),
        subfile_table.subfile_count,
    )


def _check_data_header(reader: BinaryReader, offset: int, header: _Header) -> None:
    data_header = _DataHeader.read(reader, offset)
    if data_header.magic != FIMB_MAGIC:
        raise FormatError("the GARC lacks its FIMB", code="missing-section", where="the FIMB")

    if data_header.header_size != size_of(_DataHeader):
        raise UnsupportedError("the GARC's FIMB header size isn't supported", code="bad-layout", where="the FIMB")

    if header.data_offset != offset + data_header.header_size:
        raise FormatError("the GARC's data offset disagrees with its FIMB header", code="bad-layout", where="the FIMB")

    if header.data_offset + data_header.data_size != header.file_size:
        raise FormatError("the GARC's FIMB data size disagrees with its file size", code="bad-layout", where="the FIMB")


def _read_entry(
    context: ReadContext, offset: int, payload_reader: BinaryReader, data_offset: int, alignment: int
) -> GarcEntry:
    reader = context.reader
    mask = reader.u32_at(offset)
    offset += 4
    subfiles: dict[int, bytes | memoryview] = {}
    subfile_kind = StructKind(_SubfileLocation)

    for number in range(MAX_SUBFILES):
        if not mask & (1 << number):
            continue
        location: _SubfileLocation = context.read(subfile_kind, offset)
        if not 0 <= location.size <= location.padded_end - location.start:
            raise FormatError(
                "a GARC subfile doesn't fit its padded range", offset=offset, code="bad-layout", where="the FATB"
            )

        start = data_offset + location.start
        payload_reader.check(start, location.padded_end - location.start)

        if location.start % alignment or location.padded_end % alignment:
            raise FormatError(
                f"a GARC subfile's padded range disagrees with its alignment of {alignment}",
                offset=offset,
                code="bad-layout",
                where="the FATB",
            )

        subfiles[number] = payload_reader.view_at(start, location.size)
        offset += size_of(_SubfileLocation)

    return GarcEntry(subfiles)


def _check_layout(reader: BinaryReader, garc: Garc) -> None:
    try:
        metadata, locations = _metadata(garc)
    except WriteError as error:
        raise UnsupportedError("the GARC's layout cannot be rewritten") from error

    if reader.view_at(0, len(metadata)) != metadata:
        raise UnsupportedError("garc metadata differs from the supported layout")

    for location in locations:
        padding_start = len(metadata) + location.start + location.size
        count = location.padded_end - location.start - location.size

        if reader.view_at(padding_start, count) != PADDING_BYTE * count:
            raise UnsupportedError("garc padding must contain only 0xFF", offset=padding_start, code="bad-value")


def _check_version(version: int) -> None:
    if version not in HEADER_SIZES:
        raise UnsupportedError(
            f"garcs of version 0x{version:04X} aren't supported", code="unknown-version", where="the file header"
        )


def _is_power_of_two(value: int) -> bool:
    return value > 0 and value & (value - 1) == 0


def write(garc: Garc) -> bytes:
    metadata, _ = _metadata(garc)
    writer = BinaryWriter(ByteOrder.LITTLE)
    writer.write(metadata)
    for entry in garc.entries:
        for number in sorted(entry.subfiles):
            data = entry.subfiles[number]
            writer.write(data)
            writer.write(PADDING_BYTE * (-len(data) % garc.alignment))

    return writer.getvalue()


def _metadata(garc: Garc) -> tuple[bytes, list[_SubfileLocation]]:
    _check_version(garc.version)
    _check_alignment(garc)
    _check_subfiles(garc)
    header_size = HEADER_SIZES[garc.version]
    fato_size = size_of(_EntryTableHeader) + 4 * len(garc.entries)
    entry_sizes = [4 + len(entry.subfiles) * size_of(_SubfileLocation) for entry in garc.entries]
    fatb_size = size_of(_SubfileTableHeader) + sum(entry_sizes)
    data_start = header_size + fato_size + fatb_size + size_of(_DataHeader)
    locations = _subfile_locations(garc)
    data_size = locations[-1].padded_end if locations else 0

    writer = BinaryWriter(ByteOrder.LITTLE)
    _write_header(writer, garc, data_start, locations)

    _EntryTableHeader(FATO_MAGIC, fato_size, len(garc.entries), FATO_PADDING).write(writer)
    offset = 0
    for entry_size in entry_sizes:
        writer.u32(offset)
        offset += entry_size

    _SubfileTableHeader(FATB_MAGIC, fatb_size, len(locations)).write(writer)
    subfiles = iter(locations)
    context = WriteContext(writer, base=None)
    subfile_kind = StructKind(_SubfileLocation)
    for entry in garc.entries:
        mask = sum(1 << number for number in entry.subfiles)
        writer.u32(mask)
        for _ in entry.subfiles:
            context.write(subfile_kind, next(subfiles))

    _DataHeader(FIMB_MAGIC, size_of(_DataHeader), data_size).write(writer)
    return writer.getvalue(), locations


def _write_header(writer: BinaryWriter, garc: Garc, data_offset: int, locations: list[_SubfileLocation]) -> None:
    data_size = locations[-1].padded_end if locations else 0
    _Header(
        MAGIC,
        HEADER_SIZES[garc.version],
        ByteOrder.LITTLE.bom,
        garc.version,
        SECTION_COUNT,
        data_offset,
        data_offset + data_size,
    ).write(writer)
    largest = max((location.size for location in locations), default=0)
    if garc.version == VERSION_6:
        largest_padded = max((location.padded_end - location.start for location in locations), default=0)
        writer.u32(largest_padded)
    writer.u32(largest)
    if garc.version == VERSION_6:
        writer.u32(garc.alignment)


def _check_alignment(garc: Garc) -> None:
    alignment = garc.alignment
    if not _is_power_of_two(alignment):
        raise WriteError(f"garc alignment must be a power of two, got {alignment}")

    if garc.version == VERSION_4 and alignment != VERSION_4_ALIGNMENT:
        raise WriteError(f"garc version 4 requires alignment {VERSION_4_ALIGNMENT}, got {alignment}")


def _check_subfiles(garc: Garc) -> None:
    for entry in garc.entries:
        for number in entry.subfiles:
            if number not in range(MAX_SUBFILES):
                raise WriteError(f"garc subfile number must be 0..{MAX_SUBFILES - 1}, got {number}")


def _subfile_locations(garc: Garc) -> list[_SubfileLocation]:
    locations = []
    position = 0
    for entry in garc.entries:
        for number in sorted(entry.subfiles):
            size = len(entry.subfiles[number])
            end = align_up(position + size, garc.alignment)
            locations.append(_SubfileLocation(position, end, size))
            position = end

    return locations
