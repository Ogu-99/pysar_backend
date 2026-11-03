from dataclasses import dataclass

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer
from pysar_core.binary.structs import Struct, s32, size_of, u8, u16, u32
from pysar_core.codec.audio import Audio
from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.platform import ByteOrder

BASIC = 0x80000001
SEEK = 0x80000002
CONTEXT = 0x80000003
DATA = 0x80000004
RATE = 48000


class _BasicInfo(Struct):
    kind: u32 = BASIC
    size: u32 = 24
    version: u8 = 0
    channels: u8 = 0
    frame_size: u16 = 0
    input_rate: u32 = RATE
    data_offset: u32 = 0
    seek_offset: u32 = 0
    context_offset: u32 = 0
    pre_skip: u16 = 0
    reserved: u16 = 0


class _ChunkHeader(Struct):
    kind: u32 = 0
    size: u32 = 0


class _ContextInfo(Struct):
    reserved_byte: u8 = 0
    loop_enabled: u8 = 0
    reserved_word: u16 = 0
    sample_count: s32 = 0
    loop_start: s32 = 0
    loop_end: s32 = 0


@dataclass(frozen=True, slots=True)
class NxOpus:
    channels: int
    input_rate: int
    pre_skip: int
    packets: tuple[memoryview, ...]
    ranges: tuple[int, ...]
    sample_count: int | None
    loop: tuple[int, int] | None
    byte_length: int


def read(data: Buffer) -> NxOpus:
    reader = BinaryReader(data, ByteOrder.LITTLE)
    if reader.size < size_of(_BasicInfo) or reader.u32_at(0) != BASIC:
        raise FormatError("Not a Nintendo Opus stream")

    info = _BasicInfo.read(reader, 0)
    if info.version != 0 or info.channels not in (1, 2):
        raise UnsupportedError("Nintendo Opus needs version 0 mono or stereo")

    header_end = size_of(_ChunkHeader) + info.size
    if (
        info.size < 24
        or info.input_rate <= 0
        or not header_end <= info.data_offset <= reader.size - size_of(_ChunkHeader)
    ):
        raise FormatError("Invalid Nintendo Opus header")

    seek_end = 0
    if info.seek_offset:
        if info.seek_offset < header_end:
            raise FormatError("Invalid Nintendo Opus seek-table offset")
        seek_end = _chunk_end(reader, info.seek_offset, SEEK, info.data_offset)

    data_end = _chunk_end(reader, info.data_offset, DATA, reader.size)
    count, loop = _read_context(reader, info, header_end, seek_end)
    packets, ranges = _read_packets(reader, info.data_offset + size_of(_ChunkHeader), data_end)

    return NxOpus(
        info.channels,
        info.input_rate,
        info.pre_skip,
        packets,
        ranges,
        count,
        loop,
        data_end)


def _read_context(reader: BinaryReader, info: _BasicInfo, header_end: int, seek_end: int) -> tuple[int | None, tuple[int, int] | None]:
    offset = info.context_offset

    if not offset:
        return None, None

    if offset < header_end:
        raise FormatError("Invalid Nintendo Opus context offset")

    context_end = _chunk_end(reader, offset, CONTEXT, info.data_offset, minimum=size_of(_ContextInfo))

    if info.seek_offset and offset < seek_end and info.seek_offset < context_end:
        raise FormatError("Nintendo Opus seek and context chunks overlap")

    context = _ContextInfo.read(reader, offset + size_of(_ChunkHeader))
    if context.sample_count < 0 or context.loop_enabled not in (0, 1):
        raise FormatError("Invalid Nintendo Opus context length or loop flag")

    loop = None
    if context.loop_enabled:
        if not 0 <= context.loop_start < context.loop_end <= context.sample_count:
            raise FormatError("Nintendo Opus loop is outside its samples")
        loop = context.loop_start, context.loop_end

    return context.sample_count, loop


def _read_packets(reader: BinaryReader, start: int, end: int) -> tuple[tuple[memoryview, ...], tuple[int, ...]]:
    packet_reader = BinaryReader(reader.view_at(0, end), ByteOrder.BIG)
    packets = []
    ranges = []
    offset = start
    while offset < end:
        if offset + 8 > end:
            raise FormatError("Truncated Nintendo Opus packet header", offset=offset)

        packet_size, final_range = packet_reader.unpack_at(offset, "II")
        offset += 8
        if not packet_size or offset + packet_size > end:
            raise FormatError("Truncated or empty Nintendo Opus packet", offset=offset)

        packets.append(packet_reader.view_at(offset, packet_size))
        ranges.append(final_range)
        offset += packet_size

    return tuple(packets), tuple(ranges)


def _chunk_end(reader: BinaryReader, offset: int, kind: int, limit: int, *, minimum: int = 0) -> int:
    if offset + size_of(_ChunkHeader) > limit:
        raise FormatError("Truncated Nintendo Opus chunk header", offset=offset)

    header = _ChunkHeader.read(reader, offset)
    end = offset + size_of(_ChunkHeader) + header.size
    if header.kind != kind or header.size < minimum or end > limit:
        raise FormatError("Invalid or truncated Nintendo Opus chunk", offset=offset)

    return end


def decode(stream: NxOpus, *, sample_count: int | None = None) -> Audio:
    from pysar_core.codec import opus

    count = stream.sample_count if sample_count is None else sample_count
    try:
        audio = opus.decode(
            stream.packets,
            RATE,
            stream.channels,
            pre_skip=stream.pre_skip,
            sample_count=count)
        audio.loop = stream.loop
        audio.check()
    except ValueError as error:
        raise FormatError(f"Invalid Nintendo Opus audio: {error}") from error

    return audio


def encode(audio: Audio, *, bitrate: int = 128000) -> bytes:
    from pysar_core.codec import opus

    audio.check()
    if audio.sample_rate != RATE:
        raise UnsupportedError("Nintendo Opus encoding requires 48000 Hz audio")

    encoded = opus.encode(audio, bitrate=bitrate)
    packets = BinaryWriter(ByteOrder.BIG)

    for packet, final_range in zip(encoded.packets, encoded.ranges, strict=True):
        packets.pack("II", len(packet), final_range)
        packets.write(packet)

    context_offset = size_of(_BasicInfo)
    context_size = 0x30
    data_offset = context_offset + size_of(_ChunkHeader) + context_size
    writer = BinaryWriter(ByteOrder.LITTLE)
    _BasicInfo(
        channels=audio.channel_count,
        data_offset=data_offset,
        context_offset=context_offset,
        pre_skip=encoded.pre_skip).write(writer)

    _ChunkHeader(CONTEXT, context_size).write(writer)
    loop_start, loop_end = audio.loop if audio.loop is not None else (0, 0)
    _ContextInfo(
        loop_enabled=int(audio.loop is not None),
        sample_count=audio.sample_count,
        loop_start=loop_start,
        loop_end=loop_end).write(writer)

    writer.zeros(context_size - size_of(_ContextInfo))
    _ChunkHeader(DATA, len(packets)).write(writer)
    writer.write(packets.getvalue())
    return writer.getvalue()
