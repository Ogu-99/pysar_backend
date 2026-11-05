"""Read and write Nintendo DS sequence files.

read() extracts SSEQ bytecode from its DATA block. write() wraps bytecode in the supported Nitro file layout.
Instruction decoding belongs to sequence.bytecode.
"""

from dataclasses import dataclass

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer
from pysar_core.errors import UnsupportedError
from pysar_core.formats.nitro.common import BLOCK_ALIGNMENT, FileHeader, read_blocks, write_block, write_file_header
from pysar_core.platform import ByteOrder
from pysar_core.versions import Version, VersionRange

MAGIC = "SSEQ"
VERSIONS = VersionRange(Version(1, 0), Version(1, 0))

BLOCK_MAGICS = ("DATA",)

SEQUENCE_DATA_OFFSET = 0x1C


@dataclass(slots=True)
class Sseq:
    sequence_data: bytes | memoryview = b""
    version: Version = VERSIONS.newest


def read(data: Buffer) -> Sseq:
    reader = BinaryReader(data, ByteOrder.LITTLE)
    header = FileHeader.read(reader, MAGIC, VERSIONS)
    (data_block,) = read_blocks(reader, header, BLOCK_MAGICS)

    base_offset = reader.u32_at(data_block.body)
    if base_offset != SEQUENCE_DATA_OFFSET:
        raise UnsupportedError(
            f"bytecode that doesn't start right after its offset isn't supported (at 0x{base_offset:X})"
        )

    code_size = data_block.offset + data_block.size - SEQUENCE_DATA_OFFSET
    sequence_data = reader.view_at(SEQUENCE_DATA_OFFSET, code_size)
    return Sseq(sequence_data, header.version)


def write(sseq: Sseq) -> bytes:
    writer = BinaryWriter(ByteOrder.LITTLE)
    block_count = len(BLOCK_MAGICS)
    file_size = write_file_header(writer, MAGIC, sseq.version, VERSIONS, block_count)

    with write_block(writer, "DATA", BLOCK_ALIGNMENT):
        writer.u32(SEQUENCE_DATA_OFFSET)
        writer.write(sseq.sequence_data)

    writer.fill(file_size, writer.pos)
    return writer.getvalue()
