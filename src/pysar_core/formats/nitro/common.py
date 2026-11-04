from collections.abc import Sequence
from dataclasses import dataclass
from typing import Self

from pysar_core.binary import BinaryReader, BinaryWriter, Slot
from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.formats.nw4r.file_layout import (
    BLOCK_COUNT_OFFSET,
    BLOCK_HEADER_SIZE,
    HEADER_SIZE_OFFSET,
    BlockLocation,
    read_block,
    write_block,
)
from pysar_core.platform import ByteOrder
from pysar_core.versions import Version, VersionRange

VERSIONS = VersionRange(Version(1, 0), Version(1, 0))

HEADER_SIZE = 0x10
BLOCK_ALIGNMENT = 4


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

        if reader.bytes(2) != ByteOrder.LITTLE.bom:
            raise FormatError(f"{magic} files have to be little-endian", offset=4)

        reader.byte_order = ByteOrder.LITTLE
        raw_version, file_size, header_size, block_count = reader.unpack("HIHH")
        version = Version.from_u16(raw_version)
        if version not in versions:
            raise UnsupportedError(f"{magic} version {version} is not supported only {versions}")

        if file_size > reader.size:
            raise FormatError(f"The {magic} file is cut off: expected 0x{file_size:X} bytes, got 0x{reader.size:X}")

        if file_size < header_size or header_size < HEADER_SIZE:
            raise FormatError(f"The {magic} file cannot contain its declared header.")

        return cls(magic, version, file_size, header_size, block_count)


def read_blocks(reader: BinaryReader, header: FileHeader, magics: Sequence[str]) -> list[BlockLocation]:
    if header.header_size != HEADER_SIZE:
        size = f"0x{header.header_size:X}"
        message = f"{header.magic} headers of {size} bytes aren't supported"
        raise UnsupportedError(message, offset=HEADER_SIZE_OFFSET)

    if header.block_count != len(magics):
        names = ", ".join(magics)
        message = f"{header.magic} files with {header.block_count} blocks"
        message = f"{message} aren't supported, only {names}"
        raise UnsupportedError(message, offset=BLOCK_COUNT_OFFSET)

    blocks = []
    offset = HEADER_SIZE
    for magic in magics:
        block = read_block(reader, offset, magic)
        if offset + block.size > header.file_size:
            raise FormatError(f"The {magic} block exceeds the declared file size.")

        if block.size % BLOCK_ALIGNMENT:
            raise UnsupportedError(f"{magic} blocks that aren't padded to {BLOCK_ALIGNMENT} aren't supported", offset=offset)

        blocks.append(block)
        offset += block.size

    if header.file_size > offset:
        raise UnsupportedError(f"{header.magic} files with data after their last block aren't supported", offset=offset)

    return blocks


def write_file_header(
    writer: BinaryWriter,
    magic: str,
    version: Version,
    versions: VersionRange,
    block_count: int,
    header_size: int = HEADER_SIZE,
) -> Slot:
    if version not in versions:
        raise UnsupportedError(f"Cannot write {magic} version {version}, only {versions}")

    writer.write(magic.encode("ascii"))
    writer.write(ByteOrder.LITTLE.bom)
    writer.u16(version.to_u16())
    file_size = writer.reserve("I")
    writer.pack("HH", header_size, block_count)
    return file_size


__all__ = [
    "BLOCK_ALIGNMENT",
    "BLOCK_HEADER_SIZE",
    "HEADER_SIZE",
    "VERSIONS",
    "BlockLocation",
    "FileHeader",
    "read_block",
    "read_blocks",
    "write_block",
    "write_file_header",
]
