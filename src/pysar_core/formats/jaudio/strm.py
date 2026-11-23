"""Read and write multichannel JAudio2 STRM streams.

read() retains encoded blocks and channel metadata. read_header() checks the header without walking the blocks.
build() constructs a stream from encoded channel frames. Block helpers expose channel data without decoding the audio.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Annotated

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, align_up
from pysar_core.binary.structs import Reserved, Struct, s16, size_of, u8, u16, u32
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats.jaudio.common import ALIGNMENT, Tag
from pysar_core.platform import ByteOrder

MAGIC = b"STRM"
FORMAT_ADPCM4 = 0
FORMAT_PCM16 = 1
BITS_PER_SAMPLE = 16
BLOCK_SIZE = 0x2760
CHANNEL_MAX = 6
LOOPS = 0xFFFF
VOLUME_MAX = 127
PCM16_SAMPLE_SIZE = 2
ADPCM4_FRAME_SIZE = 9
ADPCM4_FRAME_SAMPLES = 16
ADPCM4_BLOCK_FRAMES = BLOCK_SIZE // ADPCM4_FRAME_SIZE
ADPCM4_BLOCK_SAMPLES = ADPCM4_BLOCK_FRAMES * ADPCM4_FRAME_SAMPLES

History = tuple[int, int]


class StrmHeader(Struct, size=0x40):
    tag = Tag(MAGIC)
    sound_block_size: u32 = 0
    padding = Reserved(1)
    format: u8 = FORMAT_PCM16
    bits: u16 = BITS_PER_SAMPLE
    channels: u16 = 2
    loop: u16 = 0
    sample_rate: u32 = 32000
    sample_count: u32 = 0
    loop_start: u32 = 0
    loop_end: u32 = 0
    block_size: u32 = BLOCK_SIZE
    padding = Reserved(4)
    volume: u8 = VOLUME_MAX
    padding = Reserved(0x17)

    @property
    def loops(self) -> bool:
        return self.loop != 0


class BlockHeader(Struct, size=0x20):
    tag = Tag(b"BLCK")
    size: u32 = 0
    adpcm_history: Annotated[tuple[s16, ...], 2 * CHANNEL_MAX] = (0,) * (2 * CHANNEL_MAX)


HEADER_SIZE = size_of(StrmHeader)
BLOCK_HEADER_SIZE = size_of(BlockHeader)


@dataclass(slots=True)
class StrmBlock:
    size: int
    data: bytes | memoryview
    adpcm_history: tuple[int, ...] = (0,) * (2 * CHANNEL_MAX)

    def missing(self, channels: int) -> int:
        return self.size * channels - len(self.data)


@dataclass(slots=True)
class Strm:
    header: StrmHeader = field(default_factory=StrmHeader)
    blocks: list[StrmBlock] = field(default_factory=list)


def is_strm(data: Buffer) -> bool:
    start = bytes(data[: len(MAGIC) + 2])
    return start[: len(MAGIC)] == MAGIC and start[len(MAGIC) :] != b"\xff\xfe"


def samples_per_block(strm_format: int, size: int) -> int:
    if strm_format == FORMAT_PCM16:
        return size // PCM16_SAMPLE_SIZE

    return size // ADPCM4_FRAME_SIZE * ADPCM4_FRAME_SAMPLES


def channel_data(strm: Strm, channel: int) -> bytes:
    channels = strm.header.channels
    if not 0 <= channel < channels:
        raise ValueError(f"the stream has no channel {channel}")

    parts = []
    for block in strm.blocks:
        start = channel * block.size
        part = bytes(block.data[start : start + block.size])
        parts.append(part.ljust(block.size, b"\0"))

    return b"".join(parts)


def read(data: Buffer) -> Strm:
    reader = BinaryReader(data, ByteOrder.BIG)
    header = _read_header(reader)

    strm = Strm(header)
    position = HEADER_SIZE
    while position < reader.size:
        block = BlockHeader.read(reader, position)
        start = position + BLOCK_HEADER_SIZE
        end = start + block.size * header.channels

        stored = min(end, reader.size) - start
        if stored < 0 or end - start - stored >= max(block.size, 1):
            raise FormatError("the stream ends inside its last block", offset=position, code="truncated")

        strm.blocks.append(StrmBlock(block.size, reader.view_at(start, stored), block.adpcm_history))
        position = end

    return strm


def read_header(data: Buffer) -> StrmHeader:
    """Read a stream's header with the checks read() makes, except those of its sample blocks."""
    return _read_header(BinaryReader(data, ByteOrder.BIG))


def _read_header(reader: BinaryReader) -> StrmHeader:
    if not is_strm(reader.data):
        raise FormatError("not a JAudio2 stream: it doesn't start with STRM", code="bad-magic", where="the file header")

    header = StrmHeader.read(reader, 0)
    _check_header(header)
    if header.sound_block_size != reader.size - HEADER_SIZE:
        size = header.sound_block_size + HEADER_SIZE
        raise FormatError(
            f"the stream says it's {size} bytes, but has {reader.size}",
            code="truncated" if size > reader.size else "bad-layout",
        )

    return header


def _check_header(header: StrmHeader) -> None:
    if header.format not in (FORMAT_ADPCM4, FORMAT_PCM16):
        raise UnsupportedError(f"streams of the format {header.format} aren't supported")

    if header.bits != BITS_PER_SAMPLE:
        raise UnsupportedError(f"streams of {header.bits} bits aren't supported")

    if not 0 < header.channels <= CHANNEL_MAX:
        raise UnsupportedError(f"streams with {header.channels} channels aren't supported", code="bad-count")

    if header.loop not in (0, LOOPS):
        raise UnsupportedError(f"streams with the loop flag 0x{header.loop:X} aren't supported", code="bad-value")


def write(strm: Strm) -> bytes:
    _check_header(strm.header)
    channels = strm.header.channels
    writer = BinaryWriter(ByteOrder.BIG)
    blocks_size = 0
    for index, block in enumerate(strm.blocks):
        missing = block.missing(channels)
        last = index == len(strm.blocks) - 1
        if missing < 0 or missing >= max(block.size, 1) or (missing and not last):
            raise WriteError(
                f"block {index} of the stream holds {len(block.data)} bytes. Only the final channel may be truncated"
            )

        blocks_size += BLOCK_HEADER_SIZE + len(block.data)

    replace(strm.header, sound_block_size=blocks_size).write(writer)
    for block in strm.blocks:
        BlockHeader(block.size, block.adpcm_history).write(writer)
        writer.write(block.data)

    return writer.getvalue()


def keep_channels(strm: Strm, channels: Sequence[int]) -> Strm:
    count = strm.header.channels
    if not channels or any(not 0 <= channel < count for channel in channels):
        raise ValueError(f"channel indexes must be 0..{count - 1}, got {channels!r}")

    header = replace(strm.header, channels=len(channels))
    kept = Strm(header)
    for block in strm.blocks:
        parts = []
        for channel in channels:
            start = channel * block.size
            part = bytes(block.data[start : start + block.size])
            parts.append(part.ljust(block.size, b"\0"))

        history = [block.adpcm_history[2 * channel + i] for channel in channels for i in (0, 1)]
        history += [0] * (2 * CHANNEL_MAX - len(history))
        kept.blocks.append(StrmBlock(block.size, b"".join(parts), tuple(history)))

    return kept


def build(
    channels: Sequence[Buffer], sample_rate: int, *, loop: tuple[int, int] | None = None, volume: int = VOLUME_MAX
) -> Strm:
    if not 0 < len(channels) <= CHANNEL_MAX:
        raise WriteError(f"streams have 1 to {CHANNEL_MAX} channels, not {len(channels)}")

    sizes = {len(channel) for channel in channels}
    if len(sizes) != 1 or sizes.pop() % PCM16_SAMPLE_SIZE:
        raise WriteError("every channel of a stream needs the same number of samples")

    data_size = len(channels[0])
    sample_count = data_size // PCM16_SAMPLE_SIZE
    loop_start, loop_end = (0, sample_count) if loop is None else loop
    if not 0 <= loop_start < loop_end <= sample_count:
        raise WriteError(f"the loop from {loop_start} to {loop_end} doesn't fit {sample_count} samples")

    header = StrmHeader(
        format=FORMAT_PCM16,
        channels=len(channels),
        loop=0 if loop is None else LOOPS,
        sample_rate=sample_rate,
        sample_count=sample_count,
        loop_start=loop_start,
        loop_end=loop_end,
        volume=volume,
    )
    strm = Strm(header)
    for start in range(0, data_size, BLOCK_SIZE):
        size = min(BLOCK_SIZE, align_up(data_size - start, ALIGNMENT))
        parts = [bytes(channel[start : start + size]).ljust(size, b"\0") for channel in channels]
        strm.blocks.append(StrmBlock(size, b"".join(parts)))

    return strm


def build_adpcm4(
    channels: Sequence[Buffer],
    histories: Sequence[Sequence[History]],
    sample_count: int,
    sample_rate: int,
    *,
    loop: tuple[int, int] | None = None,
    volume: int = VOLUME_MAX,
) -> Strm:
    count = len(channels)
    if not 0 < count <= CHANNEL_MAX:
        raise WriteError(f"streams have 1 to {CHANNEL_MAX} channels, not {count}")

    frames = -(-sample_count // ADPCM4_FRAME_SAMPLES)
    data_size = frames * ADPCM4_FRAME_SIZE
    if any(len(channel) != data_size for channel in channels):
        raise WriteError(
            f"every channel of the stream needs {data_size} bytes of frames, those of {sample_count} samples"
        )

    blocks = -(-data_size // BLOCK_SIZE)
    if len(histories) != count or any(len(each) != blocks for each in histories):
        raise WriteError(f"every channel of the stream needs a history for each of its {blocks} blocks")

    loop_start, loop_end = (0, sample_count) if loop is None else loop
    if not 0 <= loop_start < loop_end <= sample_count:
        raise WriteError(f"the loop from {loop_start} to {loop_end} doesn't fit {sample_count} samples")

    header = StrmHeader(
        format=FORMAT_ADPCM4,
        channels=count,
        loop=0 if loop is None else LOOPS,
        sample_rate=sample_rate,
        sample_count=sample_count,
        loop_start=loop_start,
        loop_end=loop_end,
        volume=volume,
    )
    strm = Strm(header)
    for index, start in enumerate(range(0, data_size, BLOCK_SIZE)):
        size = min(BLOCK_SIZE, align_up(data_size - start, ALIGNMENT))
        parts = [bytes(channel[start : start + size]).ljust(size, b"\0") for channel in channels]
        history = [value for each in histories for value in each[index]]
        history += [0] * (2 * CHANNEL_MAX - len(history))
        strm.blocks.append(StrmBlock(size, b"".join(parts), tuple(history)))

    return strm
