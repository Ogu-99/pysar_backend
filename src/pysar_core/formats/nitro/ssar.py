"""Read and write Nintendo DS sequence collections.

read() loads sequence entry settings and shared bytecode. write() emits their offsets and the DATA block.
Each entry points into the shared code rather than owning a separate SSEQ file.
"""

from dataclasses import dataclass, field

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer
from pysar_core.binary.structs import Count, Struct, offset_of, size_of, u32
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats.nitro.common import (
    BLOCK_ALIGNMENT,
    BLOCK_HEADER_SIZE,
    HEADER_SIZE,
    FileHeader,
    read_blocks,
    write_block,
    write_file_header,
)
from pysar_core.formats.nitro.sdat.info import SeqParam
from pysar_core.platform import ByteOrder
from pysar_core.versions import Version, VersionRange

MAGIC = "SSAR"
VERSIONS = VersionRange(Version(1, 0), Version(1, 0))

BLOCK_MAGICS = ("DATA",)

NO_SEQUENCE = 0xFFFFFFFF


class SNDSeqArcSeqInfo(Struct, size=0x0C):
    offset: u32 = 0
    param: SeqParam = field(default_factory=SeqParam)


class SNDSeqArc(Struct):
    base_offset: u32 = 0
    count = Count(u32, "info")
    info: list[SNDSeqArcSeqInfo] = field(default_factory=list)


_UNUSED_INFO = SNDSeqArcSeqInfo(NO_SEQUENCE, SeqParam(bank_no=0, volume=0, channel_prio=0, player_prio=0, player_no=0))


@dataclass(slots=True)
class Ssar:
    sequences: list[SNDSeqArcSeqInfo | None] = field(default_factory=list)
    sequence_data: bytes | memoryview = b""
    version: Version = VERSIONS.newest

    @property
    def sequence_data_offset(self) -> int:
        return _code_offset(HEADER_SIZE + BLOCK_HEADER_SIZE, len(self.sequences))


def read(data: Buffer) -> Ssar:
    reader = BinaryReader(data, ByteOrder.LITTLE)
    header = FileHeader.read(reader, MAGIC, VERSIONS)
    (data_block,) = read_blocks(reader, header, BLOCK_MAGICS)
    block = SNDSeqArc.read(reader, data_block.body)

    code_offset = _code_offset(data_block.body, len(block.info))
    if block.base_offset != code_offset:
        raise UnsupportedError(f"ssar bytecode starts at 0x{block.base_offset:X}, expected 0x{code_offset:X}")

    code_end = data_block.offset + data_block.size
    if code_offset > code_end:
        raise FormatError(
            "the table of sequences runs past the DATA block", offset=data_block.offset, code="bad-offset"
        )

    sequence_data = reader.view_at(code_offset, code_end - code_offset)
    sequences: list[SNDSeqArcSeqInfo | None] = []
    info_offset = data_block.body + offset_of(SNDSeqArc, "info")
    for index, info in enumerate(block.info):
        offset = info_offset + index * size_of(SNDSeqArcSeqInfo)
        sequences.append(_sequence_of(info, len(sequence_data), offset))

    return Ssar(sequences, sequence_data, header.version)


def _sequence_of(info: SNDSeqArcSeqInfo, code_size: int, offset: int) -> SNDSeqArcSeqInfo | None:
    if info.offset == NO_SEQUENCE:
        if info != _UNUSED_INFO:
            raise UnsupportedError("unused sequences with settings are not supported", offset=offset)

        return None

    if info.offset >= code_size:
        raise FormatError(
            f"a sequence starts at 0x{info.offset:X}, after the bytecode", offset=offset, code="bad-offset"
        )

    return info


def write(ssar: Ssar) -> bytes:
    infos = [_stored_info(info, ssar.sequence_data) for info in ssar.sequences]

    writer = BinaryWriter(ByteOrder.LITTLE)
    block_count = len(BLOCK_MAGICS)
    file_size = write_file_header(writer, MAGIC, ssar.version, VERSIONS, block_count)

    with write_block(writer, "DATA", BLOCK_ALIGNMENT) as data_block:
        base_offset = _code_offset(data_block.body, len(infos))
        SNDSeqArc(base_offset, infos).write(writer)
        writer.write(ssar.sequence_data)

    writer.fill(file_size, writer.pos)
    return writer.getvalue()


def _stored_info(info: SNDSeqArcSeqInfo | None, code: Buffer) -> SNDSeqArcSeqInfo:
    if info is None:
        return _UNUSED_INFO

    if info.offset >= len(code):
        raise WriteError(f"a sequence starts at 0x{info.offset:X}, after the bytecode")

    return info


def _code_offset(body: int, count: int) -> int:
    table = offset_of(SNDSeqArc, "info") + count * size_of(SNDSeqArcSeqInfo)
    return body + table
