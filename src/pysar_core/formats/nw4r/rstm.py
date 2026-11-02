from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Annotated, ClassVar

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, Slot, align_up
from pysar_core.binary.structs import (
    Count,
    Padding,
    Struct,
    bool8,
    offset_of,
    s16,
    size_of,
    u8,
    u16,
    u32,
)
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats.nw4r.adpcm import AdpcmParamSet
from pysar_core.formats.nw4r.fields import OptionalRef, Ref, SampleRate
from pysar_core.formats.nw4r.file_layout import (
    BLOCK_HEADER_SIZE,
    FILE_HEADER_SIZE,
    HAS_SECTION_TABLE,
    FileHeader,
    check_block_layout,
    check_header_without_directory,
    fill_block_directory,
    read_block,
    read_blocks,
    reserve_block_directory,
    write_block,
    write_file_header,
    write_header_without_directory,
)
from pysar_core.versions import Feature, Version, VersionRange

MAGIC = "RSTM"
VERSIONS = VersionRange(Version(0, 1), Version(1, 0))

# Version 1.0's HEAD block refers to the StrmDataInfo, a track table and a
# channel table.
#
# Before 1.0, it holds the StrmDataInfo and the ADPCM parameters of
# each channel one after the other. Streams also seem to have no
# tracks prior to 1.0.
HEAD_TABLES = Feature("the track and channel tables of HEAD", since=Version(1, 0))

# Version 1.0 keeps the ADPCM history at the start of each block in the ADPC
# block.
# Before 1.0, the header of each block of sample data holds it.
ADPC_BLOCK = Feature("the ADPC block of block histories", since=Version(1, 0))

HEADER_SIZE = 0x40
HEADER_BLOCK_COUNT = 2
BLOCK_ALIGNMENT = 0x20

BLOCK_MAGICS = ("HEAD", "ADPC", "DATA")
SAMPLE_DATA_OFFSET = 0x20

BETA_BLOCK_MAGICS = ("HEAD", "DATA")
BETA_SAMPLE_ALIGNMENT = 0x20

# Maximum number of tracks / channels the Wii handles.
# A file could theoretically hold more tho.
MAX_CHANNELS = 16
MAX_TRACKS = 8

FORMAT_PCM8 = 0
FORMAT_PCM16 = 1
FORMAT_ADPCM = 2

ADPCM_FRAME_SIZE = 8
ADPCM_FRAME_SAMPLES = 14
PCM16_SAMPLE_SIZE = 2

TRACK_DATA_TYPE_SIMPLE = 0
TRACK_DATA_TYPE_EXTENDED = 1


#
# Structs
#


class StrmDataInfo(Struct, size=0x34):
    format: u8 = FORMAT_ADPCM
    loop_flag: bool8 = False
    num_channels: u8 = 0
    sample_rate: SampleRate = 32000
    block_header_offset: u16 = 0
    loop_start: u32 = 0
    loop_end: u32 = 0
    data_offset: u32 = 0
    num_blocks: u32 = 0
    block_size: u32 = 0
    block_samples: u32 = 0
    last_block_size: u32 = 0
    last_block_samples: u32 = 0
    last_block_padded_size: u32 = 0
    # The number of samples between two entries of the ADPC block.
    # Version 0.1 stores a u32 here as well
    adpcm_data_interval: u32 = 0
    adpcm_data_size: Annotated[u32, ADPC_BLOCK] = 0


class TrackInfo(Struct):
    DATA_TYPE: ClassVar[int] = TRACK_DATA_TYPE_SIMPLE

    channel_count = Count(u8, "channel_index_table")
    channel_index_table: list[u8] = field(default_factory=list)


class TrackInfoEx(Struct):
    """A track with its own volume and pan, as Nintendo's tools write them."""

    DATA_TYPE: ClassVar[int] = TRACK_DATA_TYPE_EXTENDED

    volume: u8 = 127
    pan: u8 = 64
    padding = Padding(6)
    channel_count = Count(u8, "channel_index_table")
    channel_index_table: list[u8] = field(default_factory=list)


class _TrackTable(Struct):
    track_count = Count(u8, "tracks")
    track_data_type: u8 = TRACK_DATA_TYPE_EXTENDED
    padding = Padding(2)
    tracks: list[Ref[TrackInfo | TrackInfoEx]] = field(default_factory=list)


class _ChannelInfo(Struct):
    # Only ADPCM streams have parameters
    adpcm_param_set: OptionalRef[AdpcmParamSet] = None


class _ChannelTable(Struct):
    channel_count = Count(u8, "channels")
    padding = Padding(3)
    channels: list[Ref[_ChannelInfo]] = field(default_factory=list)


class _HeadBlock(Struct):
    info: Ref[StrmDataInfo] = field(default_factory=StrmDataInfo)
    track_table: Ref[_TrackTable] = field(default_factory=_TrackTable)
    channel_table: Ref[_ChannelTable] = field(default_factory=_ChannelTable)


class _BetaChannelInfo(Struct, size=0x30):
    adpcm_param_set: AdpcmParamSet = field(default_factory=AdpcmParamSet)
    padding = Padding(2)


class BlockHistory(Struct, size=0x04):
    yn1: s16 = 0
    yn2: s16 = 0


@dataclass(slots=True)
class Rstm:
    info: StrmDataInfo
    # Empty in version 0.1
    tracks: list[TrackInfo | TrackInfoEx]
    # None for PCM streams
    channels: list[AdpcmParamSet | None]
    # Empty in version 0.1
    adpc_data: bytes | memoryview
    sample_data: bytes | memoryview
    version: Version = VERSIONS.newest

    @property
    def channel_count(self) -> int:
        return len(self.channels)


#
# Reading
#


def read(data: Buffer) -> Rstm:
    reader = BinaryReader(data)
    header = FileHeader.read(reader, MAGIC, VERSIONS)
    if not HAS_SECTION_TABLE.available_in(header.version):
        return _read_beta(reader, header)

    head_block, adpc_block, data_block = read_blocks(
        reader, header, BLOCK_MAGICS, header_block_count=HEADER_BLOCK_COUNT
    )
    body = head_block.body

    head_reader = BinaryReader(reader.view_at(0, head_block.offset + head_block.size))
    head = _HeadBlock.read(head_reader, body, base=body, version=header.version)

    stored_offset = reader.u32_at(data_block.body)
    if (
        head.info.data_offset != data_block.offset + SAMPLE_DATA_OFFSET
        or stored_offset != SAMPLE_DATA_OFFSET - BLOCK_HEADER_SIZE
    ):
        raise UnsupportedError(
            "RSTM sample data that doesn't start at DATA + 0x20 is not supported"
        )

    stored_type = head.track_table.track_data_type
    if any(stored_type != track.DATA_TYPE for track in head.track_table.tracks):
        raise FormatError(
            "The tracks don't have the type the track table names",
            offset=head_block.offset,
        )

    adpc_data = reader.view_at(adpc_block.body, adpc_block.size - BLOCK_HEADER_SIZE)
    sample_size = data_block.size - SAMPLE_DATA_OFFSET
    sample_data = reader.view_at(data_block.offset + SAMPLE_DATA_OFFSET, sample_size)
    _check_sample_blocks(head.info, sample_size, data_block.offset)
    channels = [channel.adpcm_param_set for channel in head.channel_table.channels]

    tracks = head.track_table.tracks
    if head.info.num_channels != len(channels):
        raise FormatError(
            f"The stream declares {head.info.num_channels} channels, "
            f"but its channel table has {len(channels)}",
            offset=body,
        )

    _check_channels(head.info.format, tracks, channels, body)
    return Rstm(head.info, tracks, channels, adpc_data, sample_data, header.version)


def _read_beta(reader: BinaryReader, header: FileHeader) -> Rstm:
    version = header.version
    check_header_without_directory(header, BETA_BLOCK_MAGICS)

    head_block = read_block(reader, FILE_HEADER_SIZE, "HEAD")
    if head_block.size != BLOCK_HEADER_SIZE:
        raise UnsupportedError(
            f"HEAD blocks of 0x{head_block.size:X} bytes in "
            f"RSTM version {version} aren't supported",
            offset=head_block.offset,
        )

    info = StrmDataInfo.read(reader, head_block.body, version=version)
    _check_beta_format(info, version)

    channels: list[AdpcmParamSet | None] = []
    offset = head_block.body + size_of(StrmDataInfo, version)
    for _ in range(info.num_channels):
        channels.append(_BetaChannelInfo.read(reader, offset).adpcm_param_set)
        offset += size_of(_BetaChannelInfo)

    samples = align_up(offset + BLOCK_HEADER_SIZE, BETA_SAMPLE_ALIGNMENT)
    if info.data_offset != samples:
        raise UnsupportedError(
            f"RSTM sample data that doesn't follow the HEAD block isn't supported, "
            f"found it at 0x{info.data_offset:X}"
        )

    data_block = read_block(reader, samples - BLOCK_HEADER_SIZE, "DATA")
    check_block_layout(header, [head_block, data_block])

    sample_size = data_block.size - BLOCK_HEADER_SIZE
    sample_data = reader.view_at(data_block.body, sample_size)
    _check_sample_blocks(info, sample_size, data_block.offset)

    return Rstm(info, [], channels, b"", sample_data, version)


def _check_sample_blocks(
    info: StrmDataInfo, sample_data_size: int, offset: int | None = None
) -> None:
    required_size = 0
    if info.num_blocks:
        block_stride = info.block_size * info.num_channels + info.block_header_offset
        last_block_stride = (
            info.last_block_padded_size * info.num_channels + info.block_header_offset
        )
        required_size = (info.num_blocks - 1) * block_stride + last_block_stride

    if required_size > sample_data_size:
        raise FormatError(
            f"The {info.num_blocks} blocks of the stream need {required_size} "
            f"bytes of samples, it has {sample_data_size}",
            offset=offset,
        )

    if info.last_block_size > info.last_block_padded_size:
        raise FormatError(
            "The last sample block is larger than its padded storage size",
            offset=offset,
        )

    block_capacity = _sample_capacity(info.format, info.block_size)
    last_block_capacity = _sample_capacity(info.format, info.last_block_padded_size)
    if (
        info.block_samples > block_capacity
        or info.last_block_samples > last_block_capacity
    ):
        raise FormatError(
            "The stream's blocks count more samples than their bytes hold",
            offset=offset,
        )


def _sample_capacity(sample_format: int, byte_count: int) -> int:
    if sample_format == FORMAT_ADPCM:
        return byte_count // ADPCM_FRAME_SIZE * ADPCM_FRAME_SAMPLES

    if sample_format == FORMAT_PCM16:
        return byte_count // PCM16_SAMPLE_SIZE

    if sample_format == FORMAT_PCM8:
        return byte_count

    raise UnsupportedError(f"RSTM sample format {sample_format} is not supported")


def _check_channels(
    sample_format: int,
    tracks: Sequence[TrackInfo | TrackInfoEx],
    channels: Sequence[AdpcmParamSet | None],
    offset: int | None = None,
) -> None:
    if sample_format == FORMAT_ADPCM and any(params is None for params in channels):
        raise FormatError("A DSP-ADPCM channel has no ADPCM parameters", offset=offset)

    for track_index, track in enumerate(tracks):
        for channel in track.channel_index_table:
            if not 0 <= channel < len(channels):
                raise FormatError(
                    f"Track {track_index} refers to nonexistent channel {channel}",
                    offset=offset,
                )


def _check_beta_format(info: StrmDataInfo, version: Version) -> None:
    if info.format != FORMAT_ADPCM:
        raise UnsupportedError(
            f"RSTM version {version} streams that aren't DSP-ADPCM aren't supported"
        )


#
# Writing
#


def write(rstm: Rstm) -> bytes:
    version = rstm.version
    _check_contents(rstm)
    if not HAS_SECTION_TABLE.available_in(version):
        return _write_beta(rstm)

    writer = BinaryWriter()
    file_size = write_file_header(
        writer, MAGIC, version, VERSIONS, HEADER_SIZE, HEADER_BLOCK_COUNT
    )
    block_directory = reserve_block_directory(writer, len(BLOCK_MAGICS))
    writer.align(HEADER_SIZE)

    with write_block(writer, "HEAD", BLOCK_ALIGNMENT) as head_block:
        _head_block(rstm).write(writer, base=head_block.body, version=version)

    with write_block(writer, "ADPC", BLOCK_ALIGNMENT) as adpc_block:
        writer.write(rstm.adpc_data)

    with write_block(writer, "DATA", BLOCK_ALIGNMENT) as data_block:
        info_offset = head_block.body + size_of(_HeadBlock)
        sample_offset_slot = _sample_data_offset_slot(info_offset, version)
        writer.fill(sample_offset_slot, data_block.offset + SAMPLE_DATA_OFFSET)

        writer.u32(SAMPLE_DATA_OFFSET - BLOCK_HEADER_SIZE)
        writer.align(SAMPLE_DATA_OFFSET, data_block.offset)
        writer.write(rstm.sample_data)

    fill_block_directory(writer, block_directory, [head_block, adpc_block, data_block])
    writer.fill(file_size, writer.pos)

    return writer.getvalue()


def _check_contents(rstm: Rstm) -> None:
    version = rstm.version
    if not HAS_SECTION_TABLE.available_in(version):
        _check_beta_format(rstm.info, version)

    info = replace(rstm.info, num_channels=rstm.channel_count)
    try:
        _check_sample_blocks(info, len(rstm.sample_data))
        _check_channels(info.format, rstm.tracks, rstm.channels)
    except FormatError as error:
        raise WriteError(str(error)) from None

    has_tracks = HEAD_TABLES.available_in(version)
    if rstm.tracks and not has_tracks:
        raise WriteError(f"RSTM version {version} streams have no tracks")

    has_adpc_block = ADPC_BLOCK.available_in(version)
    if rstm.adpc_data and not has_adpc_block:
        raise WriteError(f"RSTM version {version} streams have no ADPC block")

    has_histories = bool(rstm.adpc_data) and rstm.info.adpcm_data_size > 0
    if has_adpc_block and rstm.info.format == FORMAT_ADPCM and not has_histories:
        raise WriteError(
            f"DSP-ADPCM streams of RSTM version {version} need the histories "
            "of an ADPC block"
        )

    if has_tracks and not rstm.tracks:
        raise WriteError(f"RSTM version {version} streams need at least one track")


def _head_block(rstm: Rstm) -> _HeadBlock:
    track_types = {track.DATA_TYPE for track in rstm.tracks}
    if len(track_types) > 1:
        raise WriteError("A stream's tracks have to be all simple or all extended")

    track_data_type = track_types.pop() if track_types else TRACK_DATA_TYPE_EXTENDED
    return _HeadBlock(
        info=replace(rstm.info, num_channels=rstm.channel_count),
        track_table=_TrackTable(track_data_type, rstm.tracks),
        channel_table=_ChannelTable([_ChannelInfo(params) for params in rstm.channels]),
    )


def _write_beta(rstm: Rstm) -> bytes:
    version = rstm.version
    writer = BinaryWriter()
    block_count = len(BETA_BLOCK_MAGICS)
    file_size = write_header_without_directory(
        writer, MAGIC, version, VERSIONS, block_count
    )

    writer.write(b"HEAD")
    writer.u32(BLOCK_HEADER_SIZE)
    info_offset = writer.pos
    info = replace(rstm.info, num_channels=rstm.channel_count)
    info.write(writer, version=version)
    for params in rstm.channels:
        assert params is not None
        _BetaChannelInfo(params).write(writer)

    writer.align(BETA_SAMPLE_ALIGNMENT, -BLOCK_HEADER_SIZE)
    with write_block(writer, "DATA") as data_block:
        writer.fill(_sample_data_offset_slot(info_offset, version), data_block.body)
        writer.write(rstm.sample_data)

    writer.fill(file_size, writer.pos)

    return writer.getvalue()


def _sample_data_offset_slot(info_offset: int, version: Version) -> Slot:
    offset = info_offset + offset_of(StrmDataInfo, "data_offset", version)
    return Slot(offset, "I")


#
# Channels
#


def keep_channels(rstm: Rstm, channels: Sequence[int]) -> Rstm:
    if not channels:
        raise ValueError("Select at least one stream channel")

    count = rstm.channel_count
    for channel in channels:
        if not 0 <= channel < count:
            raise ValueError(f"The stream has no channel {channel}")

    info = rstm.info
    if (
        info.format == FORMAT_ADPCM
        and rstm.adpc_data
        and info.adpcm_data_interval != info.block_samples
    ):
        raise UnsupportedError(
            "Channel selection requires ADPC histories at sample block boundaries"
        )

    samples = bytearray()
    histories = bytearray()
    for block in range(info.num_blocks):
        last = block == info.num_blocks - 1
        size = info.last_block_padded_size if last else info.block_size
        start = block * (info.block_size * count + info.block_header_offset)
        samples += _select_block_header(rstm, start, channels)
        first = start + info.block_header_offset
        samples += _select_channel_bytes(rstm.sample_data, first, size, channels)
        if rstm.adpc_data:
            row = block * count * info.adpcm_data_size
            histories += _select_channel_bytes(
                rstm.adpc_data, row, info.adpcm_data_size, channels
            )

    return Rstm(
        info=replace(info, num_channels=len(channels)),
        tracks=_select_tracks(rstm.tracks, channels),
        channels=[rstm.channels[channel] for channel in channels],
        adpc_data=bytes(histories),
        sample_data=bytes(samples),
        version=rstm.version,
    )


def _select_block_header(rstm: Rstm, start: int, channels: Sequence[int]) -> Buffer:
    size = rstm.info.block_header_offset
    header = rstm.sample_data[start : start + size]
    if ADPC_BLOCK.available_in(rstm.version):
        return header

    entries = _select_channel_bytes(header, 0, size_of(BlockHistory), channels)
    if len(entries) > size:
        raise ValueError(
            "The selected channels' histories don't fit the sample block header"
        )

    return entries.ljust(size, b"\0")


def _select_channel_bytes(
    data: Buffer, row_offset: int, channel_size: int, channels: Sequence[int]
) -> bytes:
    parts = []
    for channel in channels:
        channel_offset = row_offset + channel * channel_size
        parts.append(data[channel_offset : channel_offset + channel_size])

    return b"".join(parts)


def _select_tracks(
    tracks: list[TrackInfo | TrackInfoEx], channels: Sequence[int]
) -> list[TrackInfo | TrackInfoEx]:
    kept = []
    for track in tracks:
        table = track.channel_index_table
        if all(index in channels for index in table):
            numbers = [channels.index(index) for index in table]
            kept.append(replace(track, channel_index_table=numbers))

    return kept
