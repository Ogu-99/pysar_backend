"""Read and write Wii sequence files and labels.

read() retains RSEQ bytecode with its named entry positions. write() rebuilds DATA and LABL blocks for the chosen
version. The sequence package handles instruction decoding.
"""

from dataclasses import dataclass, field
from typing import Annotated

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer
from pysar_core.binary.structs import Count, Kind, ReadContext, Struct, WriteContext, u32
from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.formats.nw4r.fields import Offset, Table
from pysar_core.formats.nw4r.file_layout import (
    BLOCK_HEADER_SIZE,
    HAS_SECTION_TABLE,
    SEQUENTIAL_BLOCK_ALIGNMENT,
    FileHeader,
    fill_block_directory,
    read_blocks,
    reserve_block_directory,
    write_block,
    write_file_header,
    write_header_without_directory,
)
from pysar_core.versions import Feature, Version, VersionRange

MAGIC = "RSEQ"
VERSIONS = VersionRange(Version(0, 1), Version(1, 0))

BLOCK_RELATIVE_OFFSETS = Feature("offsets counted in their block", since=Version(1, 0))

HEADER_SIZE = 0x20
BLOCK_ALIGNMENT = 0x20

BLOCK_MAGICS = ("DATA", "LABL")

SEQUENCE_DATA_OFFSET = BLOCK_HEADER_SIZE + 4


@dataclass(slots=True)
class Label:
    name: str
    offset: int


@dataclass(slots=True)
class Rseq:
    sequence_data: bytes | memoryview = b""
    labels: list[Label] = field(default_factory=list)
    version: Version = VERSIONS.newest


class _LabelName(Kind):
    def read(self, context: ReadContext, offset: int) -> tuple[str, int]:
        length = context.list_length()
        reader = context.reader
        reader.check(offset, length + 1)
        if reader.data[offset + length] != 0:
            raise FormatError("a label's name isn't terminated", offset=offset, code="bad-string")

        try:
            name = reader.bytes_at(offset, length).decode("ascii")
        except UnicodeDecodeError as error:
            raise FormatError("a label's name isn't ASCII", offset=offset, code="bad-string") from error

        if "\0" in name:
            raise FormatError("a label's name contains a zero byte", offset=offset, code="bad-string")

        return name, offset + length + 1

    def write(self, context: WriteContext, value: str) -> None:
        context.writer.cstring(value)


class _LabelInfo(Struct):
    sequence_offset: u32 = 0
    name_length = Count(u32, "name")
    name: Annotated[str, _LabelName()] = ""


class _LabelBlock(Struct):
    labels: Table[Offset[_LabelInfo]] = field(default_factory=list)


def read(data: Buffer) -> Rseq:
    reader = BinaryReader(data)
    header = FileHeader.read(reader, MAGIC, VERSIONS)
    data_block, label_block = read_blocks(reader, header, BLOCK_MAGICS)

    if data_block.size < SEQUENCE_DATA_OFFSET:
        raise FormatError(
            "the DATA section has no room for its bytecode offset",
            offset=data_block.body,
            code="bad-layout",
            where="the DATA block",
        )

    code_offset = data_block.offset + SEQUENCE_DATA_OFFSET
    stored_offset = reader.u32_at(data_block.body)
    code_base = _bytecode_offset_base(header.version, data_block.offset)
    if code_base + stored_offset != code_offset:
        raise UnsupportedError(
            f"bytecode that doesn't start right after its offset isn't supported (0x{stored_offset:X})",
            offset=data_block.body,
        )

    code_size = data_block.size - SEQUENCE_DATA_OFFSET
    sequence_data = reader.view_at(code_offset, code_size)

    label_reader = BinaryReader(reader.view_at(0, label_block.offset + label_block.size))
    base = _label_offset_base(header.version, label_block.offset)
    block = _LabelBlock.read(label_reader, label_block.body, base=base)
    labels = [Label(info.name, info.sequence_offset) for info in block.labels]
    return Rseq(sequence_data, labels, header.version)


def write(rseq: Rseq) -> bytes:
    version = rseq.version
    has_directory = HAS_SECTION_TABLE.available_in(version)
    alignment = BLOCK_ALIGNMENT if has_directory else SEQUENTIAL_BLOCK_ALIGNMENT
    block_count = len(BLOCK_MAGICS)

    writer = BinaryWriter()
    block_directory = None
    if has_directory:
        file_size = write_file_header(writer, MAGIC, version, VERSIONS, HEADER_SIZE, block_count)
        block_directory = reserve_block_directory(writer, block_count)
        writer.align(HEADER_SIZE)
    else:
        file_size = write_header_without_directory(writer, MAGIC, version, VERSIONS, block_count)

    with write_block(writer, "DATA", alignment) as data_block:
        code_offset = data_block.offset + SEQUENCE_DATA_OFFSET
        writer.u32(code_offset - _bytecode_offset_base(version, data_block.offset))
        writer.write(rseq.sequence_data)

    with write_block(writer, "LABL", alignment) as label_block:
        infos = [_LabelInfo(label.offset, label.name) for label in rseq.labels]
        base = _label_offset_base(version, label_block.offset)
        _LabelBlock(infos).write(writer, base=base)

    if block_directory is not None:
        fill_block_directory(writer, block_directory, [data_block, label_block])

    writer.fill(file_size, writer.pos)

    return writer.getvalue()


def _bytecode_offset_base(version: Version, data_offset: int) -> int:
    if BLOCK_RELATIVE_OFFSETS.available_in(version):
        return data_offset

    return 0


def _label_offset_base(version: Version, label_offset: int) -> int:
    if BLOCK_RELATIVE_OFFSETS.available_in(version):
        return label_offset + BLOCK_HEADER_SIZE

    return label_offset
