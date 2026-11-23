"""Read and write NintendoWare streamed audio.

read() retains encoded sample blocks with track and channel records. write() uses their format version and byte order.
DSP seek history and optional region metadata remain attached to the stream.

Switch versions follow nn::atk's StreamSoundFileReader, which reads versions 0.1 to 0.6.3. It reads tracks up to 0.2,
the original loop from 0.4 and a CRC-32 from 0.5. Super Mario Odyssey's streams are version 0.6.1. Each region holds a
64-byte name at 0xC0 that Switch games look regions up by. The layout is the same in every version, so read() keeps
the name of every region.
"""

import struct
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Annotated, Any, ClassVar, NamedTuple

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, Slot, align_up
from pysar_core.binary.structs import (
    Kind,
    Number,
    Padding,
    Placement,
    ReadContext,
    Reserved,
    Struct,
    WriteContext,
    bool8,
    kind_of,
    layout_of,
    size_of,
    u8,
    u16,
    u32,
)
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats.nw.common import (
    BLOCK_ALIGNMENT,
    BLOCK_HEADER_SIZE,
    DspAdpcmInfo,
    DspAdpcmLoopParam,
    ElementType,
    FileHeader,
    ImaAdpcmInfo,
    Reference,
    SizedReference,
    block_body,
    check_block_types,
    check_padding,
    empty_block_entries,
    family_of,
    fill_empty_block_entries,
    write_block,
    write_file_header,
)
from pysar_core.formats.nw.fields import OptionalRef, Ref, RefTable, Table
from pysar_core.formats.nw.wav import ENCODING_DSP_ADPCM, check_encoding, samples_in
from pysar_core.platform import Family, Platform
from pysar_core.versions import Feature, Version, VersionRange, by_platform, family_versions

KIND = "STM"
PLATFORM_VERSIONS = by_platform(
    {
        Family.CTR: VersionRange(Version(2, 0), Version(2, 3, 1)),
        Family.CAFE: VersionRange(Version(0, 1), Version(0, 4)),
    },
    switch=VersionRange(Version(0, 1), Version(0, 6, 3)),
)
VERSIONS = family_versions(PLATFORM_VERSIONS)

PLAYED_CHANNELS = {Platform.THREE_DS: 8, Platform.WII_U: 16, Platform.SWITCH: 16}
PLAYED_TRACKS = {Platform.THREE_DS: 4, Platform.WII_U: 8, Platform.SWITCH: 8}

OWN_TRACKS = Feature(
    "tracks that the game reads",
    since={Family.CTR: Version(2, 0), Family.CAFE: Version(0, 1)},
    dropped_in={Family.CTR: Version(2, 2), Family.CAFE: Version(0, 2, 0, 1)},
)

BLOCK_SIZE = 0x2000

REGIONS = Feature("regions", since={Family.CTR: Version(2, 2), Family.CAFE: Version(0, 1)})

ORIGINAL_LOOP = Feature("the original loop", since={Family.CTR: Version(2, 3), Family.CAFE: Version(0, 4)})

# The game compares it with the one of the stream's prefetch file, which has to match to be used
CHECKSUM = Feature("the checksum that prefetch files repeat", since={Family.CAFE: Version(0, 5)})


BLOCK_TYPES = (
    ElementType.STM_INFO_BLOCK,
    ElementType.STM_SEEK_BLOCK,
    ElementType.STM_REGION_BLOCK,
    ElementType.STM_DATA_BLOCK,
)

SAMPLE_DATA_OFFSET = BLOCK_ALIGNMENT - BLOCK_HEADER_SIZE

SEEK_INFO_ATOM_SIZE = 4

SURROUND_MODE_NORMAL = 0
SURROUND_MODE_FRONT_BYPASS = 1
SURROUND_MODE_PREPROCESSED = 2
SURROUND_MODE_NOT_MODIFIED = 3

REGION_INFO_SIZE = 0x100
REGION_NAME_SIZE = 0x40

REGION_CHANNELS = 8
MORE_REGION_CHANNELS = Feature("the decoder states of 16 channels in regions", since={Family.CAFE: Version(0, 1)})


def _samples_after_header() -> Reference:
    return Reference(ElementType.BYTE_STREAM, SAMPLE_DATA_OFFSET)


_RegionReference = Annotated[Reference, REGIONS]


class StreamSoundInfo(Struct, size=0x50):
    TYPE: ClassVar[int] = ElementType.STM_STREAM_INFO

    encode_method: u8 = ENCODING_DSP_ADPCM
    is_loop: bool8 = False
    channel_count: u8 = 0
    region_count: u8 = 0
    sample_rate: u32 = 32000
    loop_start: u32 = 0
    frame_count: u32 = 0
    block_count: u32 = 0
    one_block_bytes: u32 = 0
    one_block_samples: u32 = 0
    last_block_bytes: u32 = 0
    last_block_samples: u32 = 0
    last_block_padded_bytes: u32 = 0
    sizeof_seek_info_atom: u32 = SEEK_INFO_ATOM_SIZE
    seek_info_interval_samples: u32 = 0
    sample_data_offset: Reference = field(default_factory=_samples_after_header)
    region_info_bytes: Annotated[u16, REGIONS] = REGION_INFO_SIZE
    padding = Padding(2, when_feature_present=REGIONS)
    region_data_offset: _RegionReference = field(default_factory=Reference)
    original_loop_start: Annotated[u32, ORIGINAL_LOOP] = 0
    original_loop_end: Annotated[u32, ORIGINAL_LOOP] = 0
    checksum: Annotated[u32, CHECKSUM] = 0


class _ChannelIndexTable(Kind):
    def __init__(self) -> None:
        self.table = kind_of(Table[u8])

    @property
    def alignment(self) -> int:
        return layout_of(Reference).alignment

    def read(self, context: ReadContext, offset: int) -> tuple[Any, int]:
        table = offset + size_of(Reference)
        if Reference.read(context.reader, offset) != self._reference(context, table):
            raise UnsupportedError("channel indices that don't follow their TrackInfo aren't supported", offset=offset)

        return context.read_with_end(self.table, table)

    def write(self, context: WriteContext, value: Any) -> None:
        table = context.writer.pos + size_of(Reference)
        self._reference(context, table).write(context.writer)
        context.write_inline(self.table, value)

    def _reference(self, context: ReadContext | WriteContext, table: int) -> Reference:
        return Reference(ElementType.TABLE_EMBEDDING, table - context.struct_start)


_ChannelIndices = Annotated[list[int], _ChannelIndexTable()]


class TrackInfo(Struct):
    TYPE: ClassVar[int] = ElementType.STM_TRACK_INFO

    volume: u8 = 127
    pan: u8 = 64
    span: u8 = 0
    flags: u8 = SURROUND_MODE_NORMAL
    global_channel_index_table: _ChannelIndices = field(default_factory=list)


class _TrackTable(Struct):
    TYPE: ClassVar[int] = ElementType.TABLE_REFERENCE

    table: RefTable[TrackInfo] = field(default_factory=list)


DetailChannelInfo = DspAdpcmInfo | ImaAdpcmInfo


class _ChannelInfo(Struct):
    TYPE: ClassVar[int] = ElementType.STM_CHANNEL_INFO

    detail_channel_info: OptionalRef[DetailChannelInfo] = None


class _ChannelTable(Struct):
    TYPE: ClassVar[int] = ElementType.TABLE_REFERENCE

    table: RefTable[_ChannelInfo] = field(default_factory=list)


class _InfoBlockBody(Struct):
    stream_sound_info: Ref[StreamSoundInfo] = field(default_factory=StreamSoundInfo)
    track_info_table: OptionalRef[_TrackTable] = None
    channel_info_table: Ref[_ChannelTable] = field(default_factory=_ChannelTable)


class InfoBlock(NamedTuple):
    info: StreamSoundInfo
    tracks: list[TrackInfo] | None
    channels: list[DetailChannelInfo | None]


def _default_adpcm_contexts() -> tuple[DspAdpcmLoopParam, ...]:
    return tuple(DspAdpcmLoopParam() for _ in range(REGION_CHANNELS))


_AdpcmContexts = Annotated[tuple[DspAdpcmLoopParam, ...], REGION_CHANNELS]
_CONTEXTS_SIZE = REGION_CHANNELS * size_of(DspAdpcmLoopParam)
_REGION_PADDING = REGION_INFO_SIZE - struct.calcsize("II") - 2 * _CONTEXTS_SIZE - REGION_NAME_SIZE


class RegionInfo(Struct):
    start: u32 = 0
    end: u32 = 0
    adpcm_context: _AdpcmContexts = field(default_factory=_default_adpcm_contexts)
    more_adpcm_context: Annotated[_AdpcmContexts, MORE_REGION_CHANNELS] = field(default_factory=_default_adpcm_contexts)
    padding = Reserved(_CONTEXTS_SIZE, when_feature_absent=MORE_REGION_CHANNELS)
    padding = Reserved(_REGION_PADDING)
    # Kept as stored, with whatever follows the terminator. Older files leave it zero.
    stored_name: Annotated[bytes, Number(f"{REGION_NAME_SIZE}s")] = bytes(REGION_NAME_SIZE)

    @property
    def name(self) -> str:
        """The name up to its terminator. Empty for an unnamed region."""
        return self.stored_name.split(b"\0", 1)[0].decode("utf-8", "replace")


def region_name_bytes(name: str) -> bytes:
    """Store a region name the way NintendoWare's tools do, zero-padded to 64 bytes.

    Raises:
        ValueError: If the name doesn't fit with its terminator or holds a zero byte.
    """
    encoded = name.encode("utf-8")
    if b"\0" in encoded:
        raise ValueError(f"region names can't hold a zero byte, got {name!r}")

    if len(encoded) >= REGION_NAME_SIZE:
        raise ValueError(f"region names take at most {REGION_NAME_SIZE - 1} bytes, {name!r} takes {len(encoded)}")

    return encoded.ljust(REGION_NAME_SIZE, b"\0")


@dataclass(slots=True)
class Stream:
    info: StreamSoundInfo = field(default_factory=StreamSoundInfo)
    tracks: list[TrackInfo] | None = None
    channels: list[DetailChannelInfo | None] = field(default_factory=list)
    seek_data: bytes | memoryview | None = None
    regions: list[RegionInfo] = field(default_factory=list)
    region_fields: bool = False
    empty_block_entries: int = 0
    sample_data: bytes | memoryview = b""
    platform: Platform = Platform.THREE_DS
    version: Version = VERSIONS[Family.CTR].newest


def read(data: Buffer) -> Stream:
    reader = BinaryReader(data)
    header = FileHeader.read(reader, KIND)
    header.require_version(PLATFORM_VERSIONS)
    check_block_types(header, BLOCK_TYPES)
    info_block = header.require_block(ElementType.STM_INFO_BLOCK)
    data_block = header.require_block(ElementType.STM_DATA_BLOCK)

    version = header.version
    region_fields = _has_region_fields(reader, info_block, version)
    layout = REGIONS.layout_with(version, region_fields)
    info, tracks, channels = read_info_block(reader, info_block, layout)
    check_encoding(info.encode_method)
    sample_data = _read_sample_data(reader, data_block, info)
    _check_blocks(info, len(sample_data), data_block.offset)
    seek_block = header.find_block(ElementType.STM_SEEK_BLOCK)
    region_block = header.find_block(ElementType.STM_REGION_BLOCK)
    return Stream(
        info=info,
        tracks=tracks,
        channels=channels,
        seek_data=_read_seek_data(reader, seek_block),
        regions=read_regions(reader, region_block, info, version),
        sample_data=sample_data,
        platform=header.platform,
        version=version,
        region_fields=region_fields,
        empty_block_entries=empty_block_entries(header),
    )


def _has_region_fields(reader: BinaryReader, block: SizedReference, version: Version) -> bool:
    if REGIONS.available_in(version):
        return False

    stored = stored_info_size(reader, block)
    return stored is not None and stored > size_of(StreamSoundInfo, version)


def stored_info_size(reader: BinaryReader, block: SizedReference) -> int | None:
    """Return the bytes from the StreamSoundInfo to the table after it. None without a table to measure to."""
    reader = block_body(reader, block, "INFO")
    body = 0
    reference_size = size_of(Reference)
    info, *tables = [
        Reference.read(reader, start).resolve(body)
        for start in range(body, body + size_of(_InfoBlockBody), reference_size)
    ]
    following = [table for table in tables if table is not None]
    if info is None or not following:
        return None

    return min(following) - info


def read_info_block(reader: BinaryReader, block: SizedReference, version: Version) -> InfoBlock:
    contents = _InfoBlockBody.read(block_body(reader, block, "INFO"), 0, version=version)
    info = contents.stream_sound_info
    channels = [channel.detail_channel_info for channel in contents.channel_info_table.table]
    if info.channel_count != len(channels):
        raise FormatError(
            f"the stream has {info.channel_count} channels, but {len(channels)} channel infos",
            offset=block.offset,
            code="bad-count",
        )

    track_table = contents.track_info_table
    tracks = track_table.table if track_table is not None else None
    return InfoBlock(info, tracks, channels)


def _read_seek_data(reader: BinaryReader, block: SizedReference | None) -> memoryview | None:
    if block is None:
        return None

    contents = block_body(reader, block, "SEEK")
    return contents.view_at(0, contents.size)


def read_regions(
    reader: BinaryReader, block: SizedReference | None, info: StreamSoundInfo, version: Version
) -> list[RegionInfo]:
    """Read the regions of a REGN block. Prefetch files have the same block."""
    if block is None:
        if info.region_count:
            raise FormatError("the stream has regions, but no REGN block", code="missing-section")

        return []

    reader = block_body(reader, block, "REGN")
    first = info.region_data_offset.resolve(0)
    if first is None or not info.region_count:
        raise UnsupportedError("regn blocks without regions aren't supported", offset=block.offset)

    if info.region_info_bytes != REGION_INFO_SIZE:
        raise UnsupportedError(
            f"regionInfos of 0x{info.region_info_bytes:X} bytes aren't supported", offset=block.offset
        )

    check_padding(reader, 0, first)
    reader.check(first, info.region_count * REGION_INFO_SIZE)
    return [
        RegionInfo.read(reader, first + index * REGION_INFO_SIZE, version=version) for index in range(info.region_count)
    ]


def _check_blocks(info: StreamSoundInfo, stored: int, offset: int) -> None:
    blocks = info.block_count
    needed = 0
    if blocks:
        per_channel = (blocks - 1) * info.one_block_bytes + info.last_block_padded_bytes
        needed = per_channel * info.channel_count

    if needed > stored:
        raise FormatError(
            f"the {blocks} blocks of the stream need {needed} bytes of samples, it has {stored}",
            offset=offset,
            code="truncated",
        )

    held = samples_in(info.encode_method, info.one_block_bytes)
    if info.one_block_samples > held:
        raise FormatError(
            f"a block of {info.one_block_bytes} bytes holds {held} samples, not {info.one_block_samples}",
            offset=offset,
            code="bad-count",
        )

    if info.frame_count > (blocks + 1) * info.one_block_samples:
        raise FormatError(
            f"the stream counts {info.frame_count} samples, far more than its blocks hold",
            offset=offset,
            code="bad-count",
        )


def _read_sample_data(reader: BinaryReader, block: SizedReference, info: StreamSoundInfo) -> memoryview:
    reader = block_body(reader, block, "DATA")
    first = info.sample_data_offset.resolve(0)
    if first is None or not 0 <= first <= reader.size:
        raise FormatError("the samples are outside the DATA block", code="bad-offset", where="the DATA block")

    check_padding(reader, 0, first)
    return reader.view_at(first, reader.size - first)


def write(stream: Stream) -> bytes:
    version = stream.version.of(family_of(stream.platform))
    info = replace(stream.info, region_count=len(stream.regions))
    block_types = _block_types(stream)
    writer = BinaryWriter(stream.platform.byte_order)
    block_count = len(block_types) + stream.empty_block_entries
    header = write_file_header(writer, stream.platform, KIND, version, block_count)
    fill_empty_block_entries(writer, header, len(block_types))

    slots = dict(zip(block_types, header.blocks, strict=False))

    contents = InfoBlock(info, stream.tracks, stream.channels)
    layout = REGIONS.layout_with(version, stream.region_fields)
    write_info_block(writer, slots, contents, layout)

    if stream.seek_data is not None:
        with write_block(writer, slots, ElementType.STM_SEEK_BLOCK, "SEEK"):
            writer.write(stream.seek_data)

    if stream.regions:
        with write_block(writer, slots, ElementType.STM_REGION_BLOCK, "REGN"):
            write_regions(writer, info, stream.regions, version)

    with write_block(writer, slots, ElementType.STM_DATA_BLOCK, "DATA"):
        _pad_to(writer, info.sample_data_offset, "sample_data_offset")
        writer.write(stream.sample_data)

    writer.fill(header.file_size, writer.pos)
    return writer.getvalue()


def _block_types(stream: Stream) -> list[ElementType]:
    block_types = [ElementType.STM_INFO_BLOCK]
    if stream.seek_data is not None:
        block_types.append(ElementType.STM_SEEK_BLOCK)

    if stream.regions:
        block_types.append(ElementType.STM_REGION_BLOCK)

    block_types.append(ElementType.STM_DATA_BLOCK)
    return block_types


def write_info_block(
    writer: BinaryWriter, slots: Mapping[ElementType, Slot], contents: InfoBlock, version: Version
) -> None:
    info = replace(contents.info, channel_count=len(contents.channels))
    tracks = _TrackTable(contents.tracks) if contents.tracks is not None else None
    channels = _ChannelTable([_ChannelInfo(detail) for detail in contents.channels])
    body = _InfoBlockBody(info, tracks, channels)

    with write_block(writer, slots, ElementType.STM_INFO_BLOCK, "INFO"):
        body.write(writer, placement=Placement.BREADTH_FIRST, version=version)


def write_regions(writer: BinaryWriter, info: StreamSoundInfo, regions: list[RegionInfo], version: Version) -> None:
    if info.region_info_bytes != REGION_INFO_SIZE:
        raise WriteError(f"regionInfos take 0x{REGION_INFO_SIZE:X} bytes, not 0x{info.region_info_bytes:X}")

    _pad_to(writer, info.region_data_offset, "region_data_offset")
    for region in regions:
        region.write(writer, version=version)


def _pad_to(writer: BinaryWriter, reference: Reference, name: str) -> None:
    target = reference.resolve(writer.pos)
    if target is None or target < writer.pos:
        raise WriteError(f"the StreamSoundInfo's {name} has to point past the block header")

    writer.zeros(target - writer.pos)


def keep_channels(stream: Stream, channels: Sequence[int]) -> Stream:
    count = len(stream.channels)
    for channel in channels:
        if not 0 <= channel < count:
            raise ValueError(f"the stream has no channel {channel}")

    info = stream.info
    samples = bytearray()
    histories = bytearray()
    for block in range(info.block_count):
        last = block == info.block_count - 1
        size = info.last_block_padded_bytes if last else info.one_block_bytes
        start = block * info.one_block_bytes * count
        samples += _parts(stream.sample_data, start, size, channels)
        if stream.seek_data is not None:
            atom = info.sizeof_seek_info_atom
            histories += _parts(stream.seek_data, block * count * atom, atom, channels)

    tracks = None
    if stream.tracks is not None:
        tracks = _kept_tracks(stream.tracks, channels)

    seek_data = None
    if stream.seek_data is not None:
        seek_data = _padded_seek_data(bytes(histories))

    return replace(
        stream,
        tracks=tracks,
        channels=[stream.channels[channel] for channel in channels],
        seek_data=seek_data,
        regions=[_kept_region(region, channels) for region in stream.regions],
        sample_data=bytes(samples),
    )


def _parts(data: bytes | memoryview, start: int, size: int, channels: Sequence[int]) -> bytes:
    parts = []
    for channel in channels:
        begin = start + channel * size
        parts.append(data[begin : begin + size])

    return b"".join(parts)


def _padded_seek_data(histories: bytes) -> bytes:
    padded = align_up(BLOCK_HEADER_SIZE + len(histories), BLOCK_ALIGNMENT)
    return histories.ljust(padded - BLOCK_HEADER_SIZE, b"\0")


def _kept_tracks(tracks: list[TrackInfo], channels: Sequence[int]) -> list[TrackInfo]:
    kept = []
    for track in tracks:
        table = track.global_channel_index_table
        if all(index in channels for index in table):
            numbers = [channels.index(index) for index in table]
            kept.append(replace(track, global_channel_index_table=numbers))

    return kept


def _kept_region(region: RegionInfo, channels: Sequence[int]) -> RegionInfo:
    states = [*region.adpcm_context, *region.more_adpcm_context]
    blank = DspAdpcmLoopParam()
    kept = [states[channel] if channel < len(states) else blank for channel in channels]
    kept += [blank] * (len(states) - len(kept))
    return replace(
        region,
        adpcm_context=tuple(kept[:REGION_CHANNELS]),
        more_adpcm_context=tuple(kept[REGION_CHANNELS : 2 * REGION_CHANNELS]),
    )
