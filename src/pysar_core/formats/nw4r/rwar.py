"""Read and write Wii wave archives.

read() exposes embedded RWAV payloads in stored index order. write() rebuilds the wave table and data block.
The rwav module owns the format of each individual wave.
"""

from dataclasses import dataclass, field

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, align_up
from pysar_core.binary.structs import Count, Struct, offset_of, size_of, u32
from pysar_core.errors import FormatError
from pysar_core.formats.nw4r import rwav
from pysar_core.formats.nw4r.file_layout import (
    FileHeader,
    fill_block_directory,
    read_blocks,
    reserve_block_directory,
    write_block,
    write_file_header,
)
from pysar_core.formats.nw4r.references import REF_OFFSET, DataRef
from pysar_core.versions import Version, VersionRange

MAGIC = "RWAR"
VERSIONS = VersionRange(Version(1, 0), Version(1, 0))

HEADER_SIZE = 0x20
BLOCK_ALIGNMENT = 0x20

BLOCK_MAGICS = ("TABL", "DATA")

WAVE_ALIGNMENT = 0x20


class _WaveEntry(Struct, size=0x0C):
    wave_file_ref: DataRef = field(default_factory=DataRef)
    wave_file_size: u32 = 0


class _TableBlock(Struct):
    wave_count = Count(u32, "entries")
    entries: list[_WaveEntry] = field(default_factory=list)


@dataclass(slots=True)
class Rwar:
    waves: list[bytes | memoryview] = field(default_factory=list)
    version: Version = VERSIONS.newest


def read(data: Buffer) -> Rwar:
    reader, version, ranges = _wave_ranges(data)
    return Rwar([reader.view_at(offset, size) for offset, size in ranges], version)


def mislocated_waves(data: Buffer) -> list[int]:
    """Return the indices of the waves whose data location doesn't point at their DATA block."""
    return [index for index, wave in enumerate(read(data).waves) if rwav.data_location_shift(wave)]


def with_waves_located(data: Buffer) -> bytes:
    """Return a wave archive whose waves all point their data location at their DATA block.

    Only the locations change. Every wave stays where it is.
    """
    reader, _, ranges = _wave_ranges(data)
    located = bytearray(data)
    for offset, size in ranges:
        located[offset : offset + size] = rwav.with_data_located(reader.view_at(offset, size))

    return bytes(located)


def _wave_ranges(data: Buffer) -> tuple[BinaryReader, Version, list[tuple[int, int]]]:
    """Find the waves of a wave archive as (offset, size) pairs in stored index order."""
    reader = BinaryReader(data)
    header = FileHeader.read(reader, MAGIC, VERSIONS)
    table_block, data_block = read_blocks(reader, header, BLOCK_MAGICS)

    table_reader = BinaryReader(reader.view_at(0, table_block.offset + table_block.size))
    table = _TableBlock.read(table_reader, table_block.body)
    first_entry_offset = table_block.body + offset_of(_TableBlock, "entries")
    payload_start = data_block.offset + WAVE_ALIGNMENT
    payload_end = data_block.offset + data_block.size
    ranges: list[tuple[int, int]] = []
    for index, entry in enumerate(table.entries):
        entry_offset = first_entry_offset + index * size_of(_WaveEntry)
        wave_offset = entry.wave_file_ref.resolve(data_block.offset, source_offset=entry_offset)
        if wave_offset is None:
            raise FormatError("a wave archive entry is a null reference", offset=entry_offset, code="bad-offset")

        if wave_offset < payload_start or wave_offset + entry.wave_file_size > payload_end:
            raise FormatError(
                "a wave archive entry extends outside the DATA payload", offset=entry_offset, code="bad-offset"
            )

        ranges.append((wave_offset, entry.wave_file_size))

    return reader, header.version, ranges


def write(rwar: Rwar) -> bytes:
    entries = []
    wave_offset = WAVE_ALIGNMENT
    for wave in rwar.waves:
        entries.append(_WaveEntry(DataRef(REF_OFFSET, 0, wave_offset), len(wave)))
        wave_offset = align_up(wave_offset + len(wave), WAVE_ALIGNMENT)

    writer = BinaryWriter()
    block_count = len(BLOCK_MAGICS)
    file_size = write_file_header(writer, MAGIC, rwar.version, VERSIONS, HEADER_SIZE, block_count)
    block_directory = reserve_block_directory(writer, block_count)
    writer.align(HEADER_SIZE)

    with write_block(writer, "TABL", BLOCK_ALIGNMENT) as table_block:
        _TableBlock(entries).write(writer)

    with write_block(writer, "DATA", BLOCK_ALIGNMENT) as data_block:
        for wave in rwar.waves:
            writer.align(WAVE_ALIGNMENT, data_block.offset)
            writer.write(wave)

    fill_block_directory(writer, block_directory, [table_block, data_block])
    writer.fill(file_size, writer.pos)

    return writer.getvalue()
