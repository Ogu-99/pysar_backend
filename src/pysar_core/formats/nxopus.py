"""Read and write Nintendo-wrapped Opus streams.

read() retains Opus packets and stream metadata. read_header() checks the same chunks without walking the packets.
decode() converts them to Audio. encode() wraps encoded packets with Nintendo headers. The codec package handles packet
coding and sample conversion.

Switch games of the Wii U's NintendoWare family also play these files as the files of stream sounds. OpusFile holds
one opened on its own.
"""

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
# What Pysar calls a file of its own
MAGIC = "OPUS"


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


@dataclass(frozen=True, slots=True)
class Header:
    channels: int
    input_rate: int
    pre_skip: int
    sample_count: int | None
    loop: tuple[int, int] | None
    # Where the data chunk ends, from the start of the stream
    byte_length: int


def read(data: Buffer) -> NxOpus:
    reader = BinaryReader(data, ByteOrder.LITTLE)
    header, data_offset = _read_header(reader)
    packets, ranges = _read_packets(reader, data_offset + size_of(_ChunkHeader), header.byte_length)

    return NxOpus(
        header.channels,
        header.input_rate,
        header.pre_skip,
        packets,
        ranges,
        header.sample_count,
        header.loop,
        header.byte_length,
    )


def read_header(data: Buffer) -> Header:
    """Read a stream's metadata with the checks read() makes, except those of each packet."""
    return _read_header(BinaryReader(data, ByteOrder.LITTLE))[0]


def _read_header(reader: BinaryReader) -> tuple[Header, int]:
    if reader.size < size_of(_BasicInfo) or reader.u32_at(0) != BASIC:
        raise FormatError("not a Nintendo Opus stream", code="bad-magic", where="the file header")

    info = _BasicInfo.read(reader, 0)
    if info.version != 0:
        raise UnsupportedError(
            f"nintendo Opus version {info.version} is unsupported, expected 0",
            code="unknown-version",
            where="the file header",
        )
    if info.channels not in (1, 2):
        raise UnsupportedError(f"nintendo Opus channel count must be 1 or 2, got {info.channels}")

    header_end = size_of(_ChunkHeader) + info.size
    if info.size < 24:
        raise FormatError(f"nintendo Opus basic-info size must be at least 24, got {info.size}", code="bad-layout")
    if info.input_rate <= 0:
        raise FormatError(f"nintendo Opus input rate must be positive, got {info.input_rate}", code="bad-value")
    if not header_end <= info.data_offset <= reader.size - size_of(_ChunkHeader):
        raise FormatError(
            f"nintendo Opus data offset {info.data_offset} is outside the payload region",
            offset=header_end,
            code="bad-offset",
        )

    seek_end = 0
    if info.seek_offset:
        if info.seek_offset < header_end:
            raise FormatError(
                f"nintendo Opus seek offset {info.seek_offset} overlaps its {header_end}-byte header", code="bad-layout"
            )
        seek_end = _chunk_end(reader, info.seek_offset, SEEK, info.data_offset)

    data_end = _chunk_end(reader, info.data_offset, DATA, reader.size)
    count, loop = _read_context(reader, info, header_end, seek_end)

    return Header(info.channels, info.input_rate, info.pre_skip, count, loop, data_end), info.data_offset


def _read_context(
    reader: BinaryReader, info: _BasicInfo, header_end: int, seek_end: int
) -> tuple[int | None, tuple[int, int] | None]:
    offset = info.context_offset

    if not offset:
        return None, None

    if offset < header_end:
        raise FormatError(
            f"nintendo Opus context offset {offset} overlaps its {header_end}-byte header", code="bad-layout"
        )

    context_end = _chunk_end(reader, offset, CONTEXT, info.data_offset, minimum=size_of(_ContextInfo))

    if info.seek_offset and offset < seek_end and info.seek_offset < context_end:
        raise FormatError("nintendo Opus seek and context chunks overlap", code="bad-layout")

    context = _ContextInfo.read(reader, offset + size_of(_ChunkHeader))
    if context.sample_count < 0:
        raise FormatError(
            f"nintendo Opus sample count must be nonnegative, got {context.sample_count}", code="bad-count"
        )
    if context.loop_enabled not in (0, 1):
        raise FormatError(f"nintendo Opus loop flag must be 0 or 1, got {context.loop_enabled}", code="bad-value")

    loop = None
    if context.loop_enabled:
        if not 0 <= context.loop_start < context.loop_end <= context.sample_count:
            raise FormatError("nintendo Opus loop is outside its samples", code="bad-value")
        loop = context.loop_start, context.loop_end

    return context.sample_count, loop


def _read_packets(reader: BinaryReader, start: int, end: int) -> tuple[tuple[memoryview, ...], tuple[int, ...]]:
    packet_reader = BinaryReader(reader.view_at(0, end), ByteOrder.BIG)
    packets = []
    ranges = []
    offset = start
    while offset < end:
        if offset + 8 > end:
            raise FormatError("truncated Nintendo Opus packet header", offset=offset, code="truncated")

        packet_size, final_range = packet_reader.unpack_at(offset, "II")
        offset += 8
        if not packet_size or offset + packet_size > end:
            raise FormatError(
                "truncated or empty Nintendo Opus packet",
                offset=offset,
                code="truncated" if packet_size else "bad-value",
            )

        packets.append(packet_reader.view_at(offset, packet_size))
        ranges.append(final_range)
        offset += packet_size

    return tuple(packets), tuple(ranges)


def _chunk_end(reader: BinaryReader, offset: int, kind: int, limit: int, *, minimum: int = 0) -> int:
    if offset + size_of(_ChunkHeader) > limit:
        raise FormatError("truncated Nintendo Opus chunk header", offset=offset, code="truncated")

    header = _ChunkHeader.read(reader, offset)
    end = offset + size_of(_ChunkHeader) + header.size
    if header.kind != kind:
        raise FormatError(
            f"nintendo Opus chunk type is 0x{header.kind:X}, expected 0x{kind:X}", offset=offset, code="bad-magic"
        )
    if header.size < minimum:
        raise FormatError(
            f"nintendo Opus chunk size is {header.size}, expected at least {minimum}", offset=offset, code="bad-layout"
        )
    if end > limit:
        raise FormatError(
            f"nintendo Opus chunk ends at {end}, beyond container end {limit}", offset=offset, code="bad-offset"
        )

    return end


def decode(stream: NxOpus, *, sample_count: int | None = None) -> Audio:
    from pysar_core.codec import opus

    count = stream.sample_count if sample_count is None else sample_count
    try:
        audio = opus.decode(stream.packets, RATE, stream.channels, pre_skip=stream.pre_skip, sample_count=count)
        audio.loop = stream.loop
        audio.check()
    except ValueError as error:
        raise FormatError(f"cannot decode Nintendo Opus stream ({stream.channels} channels)") from error

    return audio


def encode(audio: Audio, *, bitrate: int = 128000, context: bool = True) -> bytes:
    """Encode audio as a Nintendo Opus stream.

    Args:
        context: Store the sample count and loop in a context chunk. BWAV recordings keep them in their own header.
    """
    from pysar_core.codec import opus

    audio.check()
    if audio.sample_rate != RATE:
        raise UnsupportedError(f"nintendo Opus encoding requires 48000 Hz audio, got {audio.sample_rate}")

    encoded = opus.encode(audio, bitrate=bitrate)
    packets = BinaryWriter(ByteOrder.BIG)

    for packet, final_range in zip(encoded.packets, encoded.ranges, strict=True):
        packets.pack("II", len(packet), final_range)
        packets.write(packet)

    context_offset = size_of(_BasicInfo) if context else 0
    context_size = 0x30
    data_offset = size_of(_BasicInfo) + (size_of(_ChunkHeader) + context_size if context else 0)
    writer = BinaryWriter(ByteOrder.LITTLE)
    _BasicInfo(
        channels=audio.channel_count, data_offset=data_offset, context_offset=context_offset, pre_skip=encoded.pre_skip
    ).write(writer)

    if context:
        _ChunkHeader(CONTEXT, context_size).write(writer)
        loop_start, loop_end = audio.loop if audio.loop is not None else (0, 0)
        _ContextInfo(
            loop_enabled=int(audio.loop is not None),
            sample_count=audio.sample_count,
            loop_start=loop_start,
            loop_end=loop_end,
        ).write(writer)
        writer.zeros(context_size - size_of(_ContextInfo))

    _ChunkHeader(DATA, len(packets)).write(writer)
    writer.write(packets.getvalue())
    return writer.getvalue()


@dataclass(frozen=True, slots=True)
class OpusFile:
    """The bytes of a standalone Nintendo Opus file, opened as a stream of its own."""

    data: bytes


def is_nx_opus(data: Buffer) -> bool:
    """Whether the data starts like a Nintendo Opus stream. read_header() checks the rest."""
    return bytes(data[:4]) == BASIC.to_bytes(4, "little")


def sample_count(stream: NxOpus) -> int:
    """Return how many samples the stream decodes to after its pre-skip.

    The context chunk says so where there is one. Otherwise the packets do.
    """
    if stream.sample_count is not None:
        return stream.sample_count

    from pysar_core.codec import opus

    decoded = sum(opus.packet_samples(packet, RATE) for packet in stream.packets)
    return max(decoded - stream.pre_skip, 0)
