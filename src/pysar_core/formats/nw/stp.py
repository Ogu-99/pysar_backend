"""Read and write NintendoWare stream prefetch files.

read() loads the stream metadata and available prefetch blocks. write() serializes those cached blocks.
The companion STM file supplies the remainder of the audio.
"""

from dataclasses import dataclass, field

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, align_up
from pysar_core.binary.structs import Reserved, Struct, offset_of, size_of, u32
from pysar_core.errors import UnsupportedError
from pysar_core.formats.nw.common import (
    BLOCK_HEADER_SIZE,
    NULL_TYPE,
    TABLE_COUNT_SIZE,
    ElementType,
    FileHeader,
    Reference,
    block_body,
    check_block_types,
    check_padding,
    family_of,
    of_platform,
    write_block,
    write_file_header,
)
from pysar_core.formats.nw.fields import Table
from pysar_core.formats.nw.stm import (
    DetailChannelInfo,
    InfoBlock,
    StreamSoundInfo,
    TrackInfo,
    read_info_block,
    write_info_block,
)
from pysar_core.platform import Family, Platform
from pysar_core.versions import Version, VersionRange, by_family

KIND = "STP"
VERSIONS = by_family(
    {Family.CTR: VersionRange(Version(0, 1), Version(0, 2, 2)), Family.CAFE: VersionRange(Version(0, 1), Version(0, 1))}
)

STREAM_VERSIONS = {Platform.THREE_DS: Version(2, 3, 1), Platform.WII_U: Version(0, 3)}

BLOCK_TYPES = (ElementType.STM_INFO_BLOCK, ElementType.STM_PREFETCH_DATA_BLOCK)

SAMPLE_ALIGNMENT = 0x20


class _PrefetchData(Struct, size=0x14):
    start_frame: u32 = 0
    prefetch_size: u32 = 0
    padding = Reserved(4)
    prefetch_sample: Reference = field(default_factory=Reference)


class _PrefetchDataBlockBody(Struct):
    prefetch_data_table: Table[_PrefetchData] = field(default_factory=list)


class _HeaderedPrefetchData(Struct, size=0x10):
    start_frame: u32 = 0
    padding = Reserved(4)
    prefetch_sample: Reference = field(default_factory=Reference)


class _HeaderedBlockBody(Struct):
    prefetch_data_table: Table[_HeaderedPrefetchData] = field(default_factory=list)


class _SampleHeader(Struct, size=0x10):
    size: u32 = 0
    padding = Reserved(12)


@dataclass(slots=True)
class Prefetch:
    start_frame: int = 0
    samples: bytes | memoryview = b""


@dataclass(slots=True)
class PrefetchStream:
    info: StreamSoundInfo = field(default_factory=StreamSoundInfo)
    tracks: list[TrackInfo] | None = None
    channels: list[DetailChannelInfo | None] = field(default_factory=list)
    prefetches: list[Prefetch] = field(default_factory=list)
    sample_headers: bool = False
    platform: Platform = Platform.THREE_DS
    version: Version = VERSIONS[Family.CTR].newest


def _layout(table: int, sizes: list[int], *, headers: bool) -> list[tuple[int, Reference]]:
    entry_type = _HeaderedPrefetchData if headers else _PrefetchData
    header_size = size_of(_SampleHeader) if headers else 0
    first_entry = table + TABLE_COUNT_SIZE
    position = _table_end(table, len(sizes), entry_type)
    if not headers:
        block_start = table - BLOCK_HEADER_SIZE
        position = block_start + align_up(position - block_start, SAMPLE_ALIGNMENT)

    layout = []
    for index, size in enumerate(sizes):
        entry = first_entry + index * size_of(entry_type)
        layout.append((position, Reference(NULL_TYPE, position - entry)))
        position += header_size + size

    return layout


def _table_end(table: int, count: int, entry_type: type[Struct]) -> int:
    return table + TABLE_COUNT_SIZE + count * size_of(entry_type)


def _stream_version(platform: Platform) -> Version:
    return of_platform(STREAM_VERSIONS, platform).of(family_of(platform))


def read(data: Buffer) -> PrefetchStream:
    reader = BinaryReader(data)
    header = FileHeader.read(reader, KIND)
    header.require_version(VERSIONS)
    check_block_types(header, BLOCK_TYPES)
    info_block = header.require_block(ElementType.STM_INFO_BLOCK)
    prefetch_block = header.require_block(ElementType.STM_PREFETCH_DATA_BLOCK)

    stream_version = _stream_version(header.platform)
    info, tracks, channels = read_info_block(reader, info_block, stream_version)
    reader = block_body(reader, prefetch_block, "PDAT")
    table = 0
    sample_headers = _has_sample_headers(reader, table)
    if sample_headers:
        prefetches = _read_headered_prefetches(reader, table)
    else:
        prefetches = _read_prefetches(reader, table)

    if prefetches is None:
        raise UnsupportedError(
            "pdat blocks whose samples don't follow the table aren't supported", offset=prefetch_block.offset
        )

    return PrefetchStream(
        info=info,
        tracks=tracks,
        channels=channels,
        prefetches=prefetches,
        sample_headers=sample_headers,
        platform=header.platform,
        version=header.version,
    )


def _has_sample_headers(reader: BinaryReader, table: int) -> bool:
    count = reader.u32_at(table)
    if count == 0:
        return False

    first_entry = table + TABLE_COUNT_SIZE
    field_offset = offset_of(_HeaderedPrefetchData, "prefetch_sample")
    reference = Reference.read(reader, first_entry + field_offset)
    headers = _table_end(table, count, _HeaderedPrefetchData)
    return reference.resolve(first_entry) == headers


def _read_prefetches(reader: BinaryReader, table: int) -> list[Prefetch] | None:
    entries = _PrefetchDataBlockBody.read(reader, table).prefetch_data_table
    sizes = [entry.prefetch_size for entry in entries]
    layout = _layout(table, sizes, headers=False)
    references = [reference for _, reference in layout]
    if [entry.prefetch_sample for entry in entries] != references:
        return None

    if layout:
        first_sample, _ = layout[0]
        table_end = _table_end(table, len(entries), _PrefetchData)
        check_padding(reader, table_end, first_sample)

    return [
        Prefetch(entry.start_frame, reader.view_at(start, entry.prefetch_size))
        for entry, (start, _) in zip(entries, layout, strict=True)
    ]


def _read_headered_prefetches(reader: BinaryReader, table: int) -> list[Prefetch] | None:
    entries = _HeaderedBlockBody.read(reader, table).prefetch_data_table
    headers_start = _table_end(table, len(entries), _HeaderedPrefetchData)
    sizes = []
    position = headers_start
    for _ in entries:
        size = _SampleHeader.read(reader, position).size
        sizes.append(size)
        position += size_of(_SampleHeader) + size

    layout = _layout(table, sizes, headers=True)
    references = [reference for _, reference in layout]
    if [entry.prefetch_sample for entry in entries] != references:
        return None

    header_size = size_of(_SampleHeader)
    return [
        Prefetch(entry.start_frame, reader.view_at(start + header_size, size))
        for entry, (start, _), size in zip(entries, layout, sizes, strict=True)
    ]


def write(stream: PrefetchStream) -> bytes:
    version = stream.version.of(family_of(stream.platform))
    writer = BinaryWriter(stream.platform.byte_order)
    block_count = len(BLOCK_TYPES)
    header = write_file_header(writer, stream.platform, KIND, version, block_count)
    slots = dict(zip(BLOCK_TYPES, header.blocks, strict=True))

    contents = InfoBlock(stream.info, stream.tracks, stream.channels)
    write_info_block(writer, slots, contents, _stream_version(stream.platform))

    block_type = ElementType.STM_PREFETCH_DATA_BLOCK
    padded = not stream.sample_headers
    with write_block(writer, slots, block_type, "PDAT", padded=padded):
        if stream.sample_headers:
            _write_headered_prefetches(writer, stream.prefetches)
        else:
            _write_prefetches(writer, stream.prefetches)

    writer.fill(header.file_size, writer.pos)
    return writer.getvalue()


def _write_prefetches(writer: BinaryWriter, prefetches: list[Prefetch]) -> None:
    sizes = [len(prefetch.samples) for prefetch in prefetches]
    layout = _layout(writer.pos, sizes, headers=False)
    entries = [
        _PrefetchData(prefetch.start_frame, len(prefetch.samples), reference)
        for prefetch, (_, reference) in zip(prefetches, layout, strict=True)
    ]
    _PrefetchDataBlockBody(entries).write(writer)

    for prefetch, (start, _) in zip(prefetches, layout, strict=True):
        writer.zeros(start - writer.pos)
        writer.write(prefetch.samples)


def _write_headered_prefetches(writer: BinaryWriter, prefetches: list[Prefetch]) -> None:
    sizes = [len(prefetch.samples) for prefetch in prefetches]
    layout = _layout(writer.pos, sizes, headers=True)
    entries = [
        _HeaderedPrefetchData(prefetch.start_frame, reference)
        for prefetch, (_, reference) in zip(prefetches, layout, strict=True)
    ]
    _HeaderedBlockBody(entries).write(writer)

    for prefetch in prefetches:
        _SampleHeader(len(prefetch.samples)).write(writer)
        writer.write(prefetch.samples)
