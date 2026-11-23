"""Read and write Nintendo DS streamed audio.

read() retains STRM block metadata and encoded samples. write() rebuilds the supported header and sample layout.
The codec package decodes and encodes individual audio channels.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field, replace

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer
from pysar_core.binary.structs import Reserved, Struct, bool8, size_of, u8, u16, u32
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats.nitro.common import (
    BLOCK_ALIGNMENT,
    BLOCK_HEADER_SIZE,
    FileHeader,
    read_blocks,
    write_block,
    write_file_header,
)
from pysar_core.formats.nitro.swav import FORMAT_ADPCM
from pysar_core.platform import ByteOrder
from pysar_core.versions import Version, VersionRange

MAGIC = "STRM"
VERSIONS = VersionRange(Version(1, 0), Version(1, 0))

BLOCK_MAGICS = ("HEAD", "DATA")


class SNDStrmHeader(Struct, size=0x48):
    format: u8 = FORMAT_ADPCM
    loop_flag: bool8 = False
    num_channels: u8 = 1
    padding = Reserved(1)
    sample_rate: u16 = 0
    timer: u16 = 0
    loop_start: u32 = 0
    loop_end: u32 = 0
    data_offset: u32 = 0
    num_blocks: u32 = 0
    block_size: u32 = 0
    block_samples: u32 = 0
    last_block_size: u32 = 0
    last_block_samples: u32 = 0
    padding = Reserved(0x20)


@dataclass(slots=True)
class Strm:
    info: SNDStrmHeader = field(default_factory=SNDStrmHeader)
    sample_data: bytes | memoryview = b""
    version: Version = VERSIONS.newest


def channel_blocks(strm: Strm) -> list[list[memoryview]]:
    info = strm.info
    problem = _missing_samples(info, len(strm.sample_data))
    if problem is not None:
        raise FormatError(problem, code="truncated")

    data = memoryview(strm.sample_data)
    channels = info.num_channels
    blocks: list[list[memoryview]] = [[] for _ in range(channels)]
    for block in range(info.num_blocks):
        start = block * info.block_size * channels
        size = info.block_size
        if block == info.num_blocks - 1:
            size = info.last_block_size

        for channel in range(channels):
            begin = start + channel * size
            blocks[channel].append(data[begin : begin + size])

    return blocks


def interleave_blocks(blocks: Sequence[Sequence[Buffer]]) -> bytes:
    counts = {len(channel) for channel in blocks}
    if len(counts) > 1:
        raise WriteError("every channel of a stream needs the same number of blocks")

    count = counts.pop() if counts else 0
    rows = (channel[block] for block in range(count) for channel in blocks)
    return b"".join(rows)


def keep_channels(strm: Strm, channels: Sequence[int]) -> Strm:
    count = strm.info.num_channels
    if not channels:
        raise ValueError("a stream needs at least one channel")

    for channel in channels:
        if not 0 <= channel < count:
            raise ValueError(f"the stream has no channel {channel}")

    blocks = channel_blocks(strm)
    kept = [blocks[channel] for channel in channels]
    info = replace(strm.info, num_channels=len(channels))
    return Strm(info, interleave_blocks(kept), strm.version)


def _blocks_size(info: SNDStrmHeader) -> int:
    if not info.num_blocks:
        return 0

    full = (info.num_blocks - 1) * info.block_size
    return (full + info.last_block_size) * info.num_channels


def _missing_samples(info: SNDStrmHeader, stored: int) -> str | None:
    needed = _blocks_size(info)
    if needed <= stored:
        return None

    return f"stream blocks require {needed} bytes of samples, got {stored}"


def read(data: Buffer) -> Strm:
    reader = BinaryReader(data, ByteOrder.LITTLE)
    header = FileHeader.read(reader, MAGIC, VERSIONS)
    head_block, data_block = read_blocks(reader, header, BLOCK_MAGICS)

    # Reject trailing header bytes because write() cannot preserve them.
    if head_block.size != BLOCK_HEADER_SIZE + size_of(SNDStrmHeader):
        raise UnsupportedError(
            f"head blocks of 0x{head_block.size:X} bytes are not supported", offset=head_block.offset
        )

    info = SNDStrmHeader.read(reader, head_block.body)
    if info.data_offset != data_block.body:
        raise UnsupportedError(f"strm samples start at 0x{info.data_offset:X}, expected 0x{data_block.body:X}")

    sample_size = data_block.size - BLOCK_HEADER_SIZE
    problem = _missing_samples(info, sample_size)
    if problem is not None:
        raise FormatError(problem, offset=data_block.offset, code="truncated", where="the DATA block")

    sample_data = reader.view_at(data_block.body, sample_size)
    return Strm(info, sample_data, header.version)


def write(strm: Strm) -> bytes:
    problem = _missing_samples(strm.info, len(strm.sample_data))
    if problem is not None:
        raise WriteError(problem)

    writer = BinaryWriter(ByteOrder.LITTLE)
    block_count = len(BLOCK_MAGICS)
    file_size = write_file_header(writer, MAGIC, strm.version, VERSIONS, block_count)

    with write_block(writer, "HEAD", BLOCK_ALIGNMENT) as head_block:
        data_offset = head_block.body + size_of(SNDStrmHeader) + BLOCK_HEADER_SIZE
        replace(strm.info, data_offset=data_offset).write(writer)

    with write_block(writer, "DATA", BLOCK_ALIGNMENT):
        writer.write(strm.sample_data)

    writer.fill(file_size, writer.pos)
    return writer.getvalue()
