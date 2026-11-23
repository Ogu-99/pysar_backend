"""Read and write NintendoWare stream prefetch files.

read() loads the stream metadata and available prefetch blocks. write() serializes those cached blocks.
The companion STM file supplies the remainder of the audio.

Samples are read where their references point, like the game reads them. Writing places them right after the table.

A prefetch file repeats its stream's StreamSoundInfo with the layout of a stream version. The 3DS and the Wii U use one
layout each. nn::atk's StreamSoundPrefetchFileReader reads Switch versions 0.1 to 0.5.2. It copies the StreamSoundInfo
whole, takes regions from a REGN block from version 0.3 and compares the stream's checksum from 0.4. read() tells the
Switch layout from the size the StreamSoundInfo takes. No Switch prefetch file has been checked against these rules.
"""

from dataclasses import dataclass, field, replace

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, align_up
from pysar_core.binary.structs import Reserved, Struct, offset_of, size_of, u32
from pysar_core.errors import UnsupportedError, WriteError
from pysar_core.formats.nw.common import (
    BLOCK_HEADER_SIZE,
    NULL_TYPE,
    TABLE_COUNT_SIZE,
    ElementType,
    FileHeader,
    Reference,
    SizedReference,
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
    RegionInfo,
    StreamSoundInfo,
    TrackInfo,
    read_info_block,
    read_regions,
    stored_info_size,
    write_info_block,
    write_regions,
)
from pysar_core.platform import Family, Platform
from pysar_core.versions import Feature, Version, VersionRange, by_platform, family_versions

KIND = "STP"
PLATFORM_VERSIONS = by_platform(
    {
        Family.CTR: VersionRange(Version(0, 1), Version(0, 2, 2)),
        Family.CAFE: VersionRange(Version(0, 1), Version(0, 1)),
    },
    switch=VersionRange(Version(0, 1), Version(0, 5, 2)),
)
VERSIONS = family_versions(PLATFORM_VERSIONS)

# The stream layout of the StreamSoundInfo, and the one new Switch files get
STREAM_VERSIONS = {Platform.THREE_DS: Version(2, 3, 1), Platform.WII_U: Version(0, 3), Platform.SWITCH: Version(0, 5)}

# Switch layouts by the bytes the StreamSoundInfo takes: without the original loop, with it and with the checksum too
SWITCH_STREAM_LAYOUTS = {0x44: Version(0, 3), 0x4C: Version(0, 4), 0x50: Version(0, 5)}

REGIONS = Feature("regions", since={Family.CAFE: Version(0, 3)})
# The game plays the prefetch file only when its checksum is the stream's (stm.CHECKSUM)
CHECKSUM = Feature("the checksum of the stream", since={Family.CAFE: Version(0, 4)})

# Where the REGN block goes isn't known from a file. The order of the stream's blocks is the likeliest.
BLOCK_TYPES = (ElementType.STM_INFO_BLOCK, ElementType.STM_REGION_BLOCK, ElementType.STM_PREFETCH_DATA_BLOCK)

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
    regions: list[RegionInfo] = field(default_factory=list)
    # The stream layout of info. None takes the platform's (STREAM_VERSIONS).
    stream_version: Version | None = None
    # The file stored samples away from the table, where write() doesn't put them.
    moved_samples: bool = False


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


def _stored_stream_version(reader: BinaryReader, block: SizedReference, platform: Platform) -> Version | None:
    """Return the Switch layout the StreamSoundInfo has, None on other platforms. Each of those has one."""
    if platform is not Platform.SWITCH:
        return None

    size = stored_info_size(reader, block)
    version = SWITCH_STREAM_LAYOUTS.get(size or 0)
    if version is None:
        raise UnsupportedError(f"prefetch StreamSoundInfos of {size} bytes aren't supported", offset=block.offset)

    return version.of(Family.CAFE)


def read(data: Buffer, *, as_version: Version | None = None) -> PrefetchStream:
    """Parse a prefetch file.

    Args:
        as_version: Read with this supported version's layout whatever the header says. The result has this version.
            None requires a supported version in the header.

    Raises:
        UnsupportedError: If the version isn't supported.
    """
    reader = BinaryReader(data)
    header = FileHeader.read(reader, KIND)
    if as_version is not None:
        header.version = as_version

    header.require_version(PLATFORM_VERSIONS)
    check_block_types(header, BLOCK_TYPES)
    info_block = header.require_block(ElementType.STM_INFO_BLOCK)
    prefetch_block = header.require_block(ElementType.STM_PREFETCH_DATA_BLOCK)

    stored_version = _stored_stream_version(reader, info_block, header.platform)
    stream_version = stored_version or _stream_version(header.platform)
    info, tracks, channels = read_info_block(reader, info_block, stream_version)
    regions = []
    # Older prefetch files copy the region count of their stream without its regions
    if REGIONS.available_in(header.version):
        regions = read_regions(reader, header.find_block(ElementType.STM_REGION_BLOCK), info, stream_version)
    reader = block_body(reader, prefetch_block, "PDAT")
    table = 0
    sample_headers = _has_sample_headers(reader, table)
    moved = False
    if sample_headers:
        headered = _read_headered_prefetches(reader, table)
        if headered is None:
            raise UnsupportedError(
                "pdat blocks whose samples don't follow the table aren't supported", offset=prefetch_block.offset
            )

        prefetches = headered
    else:
        prefetches, moved = _read_prefetches(reader, table)

    return PrefetchStream(
        info=info,
        tracks=tracks,
        channels=channels,
        prefetches=prefetches,
        sample_headers=sample_headers,
        platform=header.platform,
        version=header.version,
        moved_samples=moved,
        regions=regions,
        stream_version=stored_version,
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


def _read_prefetches(reader: BinaryReader, table: int) -> tuple[list[Prefetch], bool]:
    """Read the samples where the table points.

    Returns:
        The prefetches and whether any samples lie away from where write() places them.
    """
    entries = _PrefetchDataBlockBody.read(reader, table).prefetch_data_table
    sizes = [entry.prefetch_size for entry in entries]
    layout = _layout(table, sizes, headers=False)
    references = [reference for _, reference in layout]
    if [entry.prefetch_sample for entry in entries] == references:
        if layout:
            first_sample, _ = layout[0]
            table_end = _table_end(table, len(entries), _PrefetchData)
            check_padding(reader, table_end, first_sample)

        starts = [start for start, _ in layout]
        moved = False
    else:
        first_entry = table + TABLE_COUNT_SIZE
        entry_size = size_of(_PrefetchData)
        starts = [entry.prefetch_sample.target(first_entry + index * entry_size) for index, entry in enumerate(entries)]
        moved = True

    prefetches = [
        Prefetch(entry.start_frame, reader.view_at(start, entry.prefetch_size))
        for entry, start in zip(entries, starts, strict=True)
    ]
    return prefetches, moved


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
    """Serialize a prefetch file.

    Raises:
        WriteError: If its version has no regions but it has some.
    """
    version = stream.version.of(family_of(stream.platform))
    if stream.regions and not REGIONS.available_in(version):
        raise WriteError(f"{stream.platform.value} prefetch files of version {version} have no regions")

    block_types = [block for block in BLOCK_TYPES if stream.regions or block != ElementType.STM_REGION_BLOCK]
    writer = BinaryWriter(stream.platform.byte_order)
    header = write_file_header(writer, stream.platform, KIND, version, len(block_types))
    slots = dict(zip(block_types, header.blocks, strict=True))

    stream_version = stream.stream_version or _stream_version(stream.platform)
    info = stream.info
    if REGIONS.available_in(version):
        info = replace(info, region_count=len(stream.regions))
    contents = InfoBlock(info, stream.tracks, stream.channels)
    write_info_block(writer, slots, contents, stream_version)
    if stream.regions:
        with write_block(writer, slots, ElementType.STM_REGION_BLOCK, "REGN"):
            write_regions(writer, info, stream.regions, stream_version)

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
