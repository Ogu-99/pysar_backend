"""Read and construct Wii sound-file headers and blocks.

Readers validate block ranges before resolving their contents. Writers reserve header space and fill block positions
after payload placement. The layout records are shared by the individual NW4R formats.
"""

import struct
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Self

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, Slot
from pysar_core.binary.structs import Struct, size_of, u32
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.platform import ByteOrder
from pysar_core.versions import Feature, Version, VersionRange

BLOCK_HEADER_FORMAT = "4sI"
BLOCK_HEADER_SIZE = 8
BLOCK_SIZE_OFFSET = 4

HEADER_SIZE_OFFSET = 0x0C
BLOCK_COUNT_OFFSET = 0x0E

HAS_SECTION_TABLE = Feature("a table of section offsets and sizes in the file header", since=Version(1, 0))

FILE_HEADER_SIZE = 0x10

SEQUENTIAL_BLOCK_ALIGNMENT = 4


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
            raise FormatError(
                f"expected a {magic} file, got {found!r}", offset=0, code="bad-magic", where="the file header"
            )

        if reader.bytes(2) != ByteOrder.BIG.bom:
            raise FormatError(
                f"expected big-endian {magic!r} data", offset=4, code="bad-magic", where="the file header"
            )

        reader.byte_order = ByteOrder.BIG
        raw_version, file_size, header_size, block_count = reader.unpack("HIHH")
        version = Version.from_u16(raw_version)
        if version not in versions:
            raise UnsupportedError(
                f"unsupported {magic!r} version {version}, expected {versions}",
                code="unknown-version",
                where="the file header",
            )

        if file_size > reader.size:
            raise FormatError(
                f"the {magic} file is cut off: expected 0x{file_size:X} bytes, got 0x{reader.size:X}", code="truncated"
            )

        if header_size < FILE_HEADER_SIZE or header_size > file_size:
            raise FormatError(
                f"the {magic} header size 0x{header_size:X} doesn't fit its file",
                offset=HEADER_SIZE_OFFSET,
                code="bad-layout",
                where="the file header",
            )

        return cls(magic, version, file_size, header_size, block_count)


def write_file_header(
    writer: BinaryWriter, magic: str, version: Version, versions: VersionRange, header_size: int, block_count: int
) -> Slot:
    if version not in versions:
        raise UnsupportedError(f"cannot write {magic} version {version}, only {versions}")

    if writer.byte_order is not ByteOrder.BIG:
        raise WriteError("nw4r file headers require a big-endian writer")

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
        """Byte offset of the block payload after its header."""
        return self.offset + BLOCK_HEADER_SIZE


def read_block(reader: BinaryReader, offset: int, magic: str) -> BlockLocation:
    found, size = reader.unpack_at(offset, BLOCK_HEADER_FORMAT)
    if found != magic.encode("ascii"):
        raise FormatError(
            f"expected a {magic} block, got {found!r}", offset=offset, code="bad-magic", where=f"the {magic} block"
        )

    if size < BLOCK_HEADER_SIZE:
        raise FormatError(
            f"the {magic} block is shorter than its header",
            offset=offset,
            code="bad-layout",
            where=f"the {magic} block",
        )

    reader.check(offset, size)
    return BlockLocation(offset, size)


def check_block(reader: BinaryReader, block: BlockLocation, magic: str) -> None:
    """Check a block against the entry that the file header has for it.

    The block may give a smaller size than its entry when zeros fill the rest.
    Some tools leave the padding after a block out of the block's own size.
    The game finds blocks through the file header, so it reads these files.
    """
    stored = read_block(reader, block.offset, magic)
    if block.size == stored.size or _is_padding(reader, block.offset + stored.size, block.size - stored.size):
        return

    raise FormatError(
        f"the {magic} block entry lists {block.size} bytes but stores {stored.size}",
        offset=block.offset,
        code="bad-layout",
        where=f"the {magic} block",
    )


def _is_padding(reader: BinaryReader, offset: int, size: int) -> bool:
    """Tell whether size bytes at offset are inside the data and all zero."""
    if size <= 0 or offset + size > reader.size:
        return False

    return not any(reader.view_at(offset, size))


def blocks_with_uncounted_padding(data: Buffer) -> list[BlockLocation]:
    """Return the header entries of blocks that leave padding out of their own size.

    Such a block gives a smaller size than its entry, and zeros fill the rest.
    The list is empty for a file without a block directory.
    """
    reader = BinaryReader(data, ByteOrder.BIG)
    if reader.size < FILE_HEADER_SIZE or reader.bytes_at(4, 2) != ByteOrder.BIG.bom:
        return []

    (header_size,) = reader.unpack_at(HEADER_SIZE_OFFSET, "H")
    entry_size = size_of(BlockLocation)
    count = (min(header_size, reader.size) - FILE_HEADER_SIZE) // entry_size

    found = []
    for index in range(count):
        block = BlockLocation.read(reader, FILE_HEADER_SIZE + index * entry_size)

        # The entry of a block that the file doesn't have is zero.
        if not block.offset or block.body > reader.size:
            continue

        _, own_size = reader.unpack_at(block.offset, BLOCK_HEADER_FORMAT)
        if _is_padding(reader, block.offset + own_size, block.size - own_size):
            found.append(block)

    return found


def with_padding_counted(data: Buffer) -> bytes:
    """Return a file whose blocks give the sizes that their header entries list."""
    patched = bytearray(data)
    for block in blocks_with_uncounted_padding(data):
        struct.pack_into(">I", patched, block.offset + BLOCK_SIZE_OFFSET, block.size)

    return bytes(patched)


def read_block_directory(
    reader: BinaryReader, header: FileHeader, entry_count: int, *, header_block_count: int | None = None
) -> list[BlockLocation]:
    expected_count = entry_count if header_block_count is None else header_block_count
    if header.block_count != expected_count:
        raise UnsupportedError(
            f"expected {expected_count} {header.magic} blocks, got {header.block_count}",
            offset=BLOCK_COUNT_OFFSET,
            code="bad-count",
            where="the file header",
        )

    entry_size = size_of(BlockLocation)
    directory_size = entry_size * entry_count
    if FILE_HEADER_SIZE + directory_size > header.header_size:
        raise FormatError(
            f"the {header.magic} block directory doesn't fit its header",
            offset=HEADER_SIZE_OFFSET,
            code="bad-layout",
            where="the file header",
        )

    blocks = [BlockLocation.read(reader, FILE_HEADER_SIZE + index * entry_size) for index in range(entry_count)]
    reader.seek(FILE_HEADER_SIZE + directory_size)
    return blocks


def read_blocks(
    reader: BinaryReader, header: FileHeader, magics: Sequence[str], *, header_block_count: int | None = None
) -> list[BlockLocation]:
    if not HAS_SECTION_TABLE.available_in(header.version):
        return read_sequential_blocks(reader, header, magics)

    blocks = read_block_directory(reader, header, len(magics), header_block_count=header_block_count)

    for magic, block in zip(magics, blocks, strict=True):
        check_block(reader, block, magic)

    check_block_layout(header, blocks)
    return blocks


def read_sequential_blocks(reader: BinaryReader, header: FileHeader, magics: Sequence[str]) -> list[BlockLocation]:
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
                "a block overlaps the file header or another block", offset=block.offset, code="bad-layout"
            )

        end = block.offset + block.size
        if end > header.file_size:
            raise FormatError(
                f"a block extends past the declared {header.magic} file size", offset=block.offset, code="bad-offset"
            )

    if header.file_size > end:
        raise UnsupportedError(
            f"unsupported trailing data after the last {header.magic!r} block", offset=end, code="bad-layout"
        )


def check_header_without_directory(header: FileHeader, magics: Sequence[str]) -> None:
    if header.header_size != FILE_HEADER_SIZE:
        raise UnsupportedError(
            f"unsupported {header.magic!r} header size 0x{header.header_size:X} without a block directory",
            offset=HEADER_SIZE_OFFSET,
            code="bad-layout",
            where="the file header",
        )

    if header.block_count != len(magics):
        names = ", ".join(magics)
        raise UnsupportedError(
            f"unsupported {header.magic!r} block count {header.block_count}, expected {names}",
            offset=BLOCK_COUNT_OFFSET,
            code="bad-count",
            where="the file header",
        )


def write_header_without_directory(
    writer: BinaryWriter, magic: str, version: Version, versions: VersionRange, block_count: int
) -> Slot:
    return write_file_header(writer, magic, version, versions, FILE_HEADER_SIZE, block_count)


def reserve_block_directory(writer: BinaryWriter, entry_count: int) -> tuple[int, ...]:
    entry_size = size_of(BlockLocation)
    start = writer.pos
    writer.zeros(entry_size * entry_count)
    return tuple(start + index * entry_size for index in range(entry_count))


def fill_block_directory(writer: BinaryWriter, entry_offsets: Sequence[int], blocks: Sequence[BlockLocation]) -> None:
    for offset, block in zip(entry_offsets, blocks, strict=True):
        writer.write_at(offset, block.to_bytes(byte_order=writer.byte_order))


@contextmanager
def write_block(writer: BinaryWriter, magic: str, alignment: int = 1) -> Iterator[BlockLocation]:
    block = BlockLocation(writer.pos, 0)
    writer.write(magic.encode("ascii"))
    size = writer.reserve("I")

    yield block

    writer.align(alignment)
    block.size = writer.pos - block.offset
    writer.fill(size, block.size)
