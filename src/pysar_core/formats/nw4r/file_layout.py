from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Self

from pysar_core.binary import BinaryReader, BinaryWriter, Slot
from pysar_core.binary.structs import Struct, size_of, u32
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.platform import ByteOrder
from pysar_core.versions import Feature, Version, VersionRange

BLOCK_HEADER_FORMAT = "4sI"
BLOCK_HEADER_SIZE = 8

HEADER_SIZE_OFFSET = 0x0C
BLOCK_COUNT_OFFSET = 0x0E

HAS_SECTION_TABLE = Feature(
    "a table of section offsets and sizes in the file header", since=Version(1, 0)
)

FILE_HEADER_SIZE = 0x10

SEQUENTIAL_BLOCK_ALIGNMENT = 4

#
# File header and blocks
#


@dataclass(slots=True)
class FileHeader:
    magic: str
    version: Version
    file_size: int
    header_size: int
    block_count: int

    @classmethod
    def read(cls, reader: BinaryReader, magic: str, versions: VersionRange) -> Self:
        reader.seek(0)
        found = reader.magic()
        if found != magic:
            raise FormatError(f"Expected a {magic} file, got {found!r}", offset=0)

        if reader.bytes(2) != ByteOrder.BIG.bom:
            raise FormatError(f"{magic} files have to be big-endian", offset=4)

        reader.byte_order = ByteOrder.BIG
        raw_version, file_size, header_size, block_count = reader.unpack("HIHH")
        version = Version.from_u16(raw_version)
        if version not in versions:
            message = f"{magic} version {version} is not supported"
            raise UnsupportedError(f"{message}, only {versions}")

        if file_size > reader.size:
            sizes = f"expected 0x{file_size:X} bytes, got 0x{reader.size:X}"
            raise FormatError(f"The {magic} file is cut off: {sizes}")

        if header_size < FILE_HEADER_SIZE or header_size > file_size:
            message = f"The {magic} header size 0x{header_size:X} doesn't fit its file"
            raise FormatError(message, offset=HEADER_SIZE_OFFSET)

        return cls(magic, version, file_size, header_size, block_count)


def write_file_header(
    writer: BinaryWriter,
    magic: str,
    version: Version,
    versions: VersionRange,
    header_size: int,
    block_count: int,
) -> Slot:
    if version not in versions:
        message = f"Cannot write {magic} version {version}, only {versions}"
        raise UnsupportedError(message)

    if writer.byte_order is not ByteOrder.BIG:
        raise WriteError("NW4R file headers require a big-endian writer")

    writer.write(magic.encode("ascii"))
    writer.write(ByteOrder.BIG.bom)
    writer.u16(version.to_u16())
    file_size = writer.reserve("I")
    writer.pack("HH", header_size, block_count)
    return file_size


class BlockLocation(Struct):
    offset: u32 = 0
    size: u32 = 0

    @property
    def body(self) -> int:
        """Where the contents of the block start"""
        return self.offset + BLOCK_HEADER_SIZE


def read_block(reader: BinaryReader, offset: int, magic: str) -> BlockLocation:
    found, size = reader.unpack_at(offset, BLOCK_HEADER_FORMAT)
    if found != magic.encode("ascii"):
        raise FormatError(f"Expected a {magic} block, got {found!r}", offset=offset)

    if size < BLOCK_HEADER_SIZE:
        raise FormatError(
            f"The {magic} block is shorter than its header", offset=offset
        )

    reader.check(offset, size)
    return BlockLocation(offset, size)


def check_block(reader: BinaryReader, block: BlockLocation, magic: str) -> None:
    stored = read_block(reader, block.offset, magic)
    if block.size != stored.size:
        raise FormatError(
            f"The {magic} block entry lists {block.size} bytes "
            f"but stores {stored.size}",
            offset=block.offset,
        )


def read_block_directory(
    reader: BinaryReader,
    header: FileHeader,
    entry_count: int,
    *,
    header_block_count: int | None = None,
) -> list[BlockLocation]:
    expected_count = entry_count if header_block_count is None else header_block_count
    if header.block_count != expected_count:
        raise UnsupportedError(
            f"Expected {expected_count} {header.magic} blocks, "
            f"got {header.block_count}",
            offset=BLOCK_COUNT_OFFSET,
        )

    entry_size = size_of(BlockLocation)
    directory_size = entry_size * entry_count
    if FILE_HEADER_SIZE + directory_size > header.header_size:
        raise FormatError(
            f"The {header.magic} block directory doesn't fit its header",
            offset=HEADER_SIZE_OFFSET,
        )

    blocks = [
        BlockLocation.read(reader, FILE_HEADER_SIZE + index * entry_size)
        for index in range(entry_count)
    ]
    reader.seek(FILE_HEADER_SIZE + directory_size)
    return blocks


def read_blocks(
    reader: BinaryReader,
    header: FileHeader,
    magics: Sequence[str],
    *,
    header_block_count: int | None = None,
) -> list[BlockLocation]:
    if not HAS_SECTION_TABLE.available_in(header.version):
        return read_sequential_blocks(reader, header, magics)

    blocks = read_block_directory(
        reader, header, len(magics), header_block_count=header_block_count
    )

    for magic, block in zip(magics, blocks, strict=True):
        check_block(reader, block, magic)

    check_block_layout(header, blocks)
    return blocks


def read_sequential_blocks(
    reader: BinaryReader, header: FileHeader, magics: Sequence[str]
) -> list[BlockLocation]:
    check_header_without_directory(header, magics)
    blocks = []
    offset = FILE_HEADER_SIZE
    for magic in magics:
        block = read_block(reader, offset, magic)
        blocks.append(block)
        offset += block.size

    check_block_layout(header, blocks)
    return blocks


def check_block_layout(header: FileHeader, blocks: Sequence[BlockLocation]) -> None:
    end = header.header_size
    for block in sorted(blocks, key=lambda block: block.offset):
        if block.offset < end:
            raise FormatError(
                "A block overlaps the file header or another block", offset=block.offset
            )

        end = block.offset + block.size
        if end > header.file_size:
            raise FormatError(
                f"A block extends past the declared {header.magic} file size",
                offset=block.offset,
            )

    if header.file_size > end:
        raise UnsupportedError(
            f"{header.magic} files with data after their last block aren't supported",
            offset=end,
        )


def check_header_without_directory(header: FileHeader, magics: Sequence[str]) -> None:
    if header.header_size != FILE_HEADER_SIZE:
        raise UnsupportedError(
            f"{header.magic} headers of 0x{header.header_size:X} "
            f"bytes without a block directory aren't supported",
            offset=HEADER_SIZE_OFFSET,
        )

    if header.block_count != len(magics):
        names = ", ".join(magics)
        message = f"{header.magic} files with {header.block_count} blocks"
        message = f"{message} aren't supported, only {names}"
        raise UnsupportedError(message, offset=BLOCK_COUNT_OFFSET)


def write_header_without_directory(
    writer: BinaryWriter,
    magic: str,
    version: Version,
    versions: VersionRange,
    block_count: int,
) -> Slot:
    return write_file_header(
        writer, magic, version, versions, FILE_HEADER_SIZE, block_count
    )


def reserve_block_directory(writer: BinaryWriter, entry_count: int) -> tuple[int, ...]:
    entry_size = size_of(BlockLocation)
    start = writer.pos
    writer.zeros(entry_size * entry_count)
    return tuple(start + index * entry_size for index in range(entry_count))


def fill_block_directory(
    writer: BinaryWriter, entry_offsets: Sequence[int], blocks: Sequence[BlockLocation]
) -> None:
    for offset, block in zip(entry_offsets, blocks, strict=True):
        writer.write_at(offset, block.to_bytes(byte_order=writer.byte_order))


@contextmanager
def write_block(
    writer: BinaryWriter, magic: str, alignment: int = 1
) -> Iterator[BlockLocation]:
    block = BlockLocation(writer.pos, 0)
    writer.write(magic.encode("ascii"))
    size = writer.reserve("I")

    yield block

    writer.align(alignment)
    block.size = writer.pos - block.offset
    writer.fill(size, block.size)
