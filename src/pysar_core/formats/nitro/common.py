"""Read and validate common Nitro sound-file headers.

Nitro format readers share these header and block records. Header checks establish the supported byte order and
version before individual readers follow file-relative offsets.
"""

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


@dataclass(slots=True)
class FileHeader:
    magic: str
    version: Version
    file_size: int
    header_size: int
    block_count: int

    @classmethod
    def read(cls, reader: BinaryReader, magic: str, versions: VersionRange, *, tolerant: bool = False) -> Self:
        """Read and check the file header.

        Args:
            tolerant: Accept unknown versions and files shorter than their declared size. The caller compares them.
        """
        reader.seek(0)
        found = reader.magic()
        if found != magic:
            raise FormatError(
                f"expected a {magic} file, got {found!r}", offset=0, code="bad-magic", where="the file header"
            )

        if reader.bytes(2) != ByteOrder.LITTLE.bom:
            raise FormatError(
                f"expected little-endian {magic!r} data", offset=4, code="bad-magic", where="the file header"
            )

        reader.byte_order = ByteOrder.LITTLE
        raw_version, file_size, header_size, block_count = reader.unpack("HIHH")
        version = Version.from_u16(raw_version)
        if version not in versions and not tolerant:
            raise UnsupportedError(
                f"unsupported {magic!r} version {version}, expected {versions}",
                code="unknown-version",
                where="the file header",
            )

        if file_size > reader.size and not tolerant:
            raise FormatError(
                f"the {magic} file is cut off: expected 0x{file_size:X} bytes, got 0x{reader.size:X}", code="truncated"
            )

        if file_size < header_size or header_size < HEADER_SIZE:
            raise FormatError(
                f"the {magic} file cannot contain its declared header", code="bad-layout", where="the file header"
            )

        return cls(magic, version, file_size, header_size, block_count)


def read_blocks(reader: BinaryReader, header: FileHeader, magics: Sequence[str]) -> list[BlockLocation]:
    if header.header_size != HEADER_SIZE:
        size = f"0x{header.header_size:X}"
        raise UnsupportedError(
            f"unsupported {header.magic!r} header size {size}",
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

    blocks = []
    offset = HEADER_SIZE
    for magic in magics:
        block = read_block(reader, offset, magic)
        if offset + block.size > header.file_size:
            raise FormatError(
                f"the {magic} block exceeds the declared file size", code="bad-offset", where=f"the {magic} block"
            )

        if block.size % BLOCK_ALIGNMENT:
            raise UnsupportedError(
                f"expected {BLOCK_ALIGNMENT}-byte block alignment for {magic!r}",
                offset=offset,
                code="bad-layout",
                where=f"the {magic} block",
            )

        blocks.append(block)
        offset += block.size

    if header.file_size > offset:
        raise UnsupportedError(
            f"unsupported trailing data after the last {header.magic!r} block", offset=offset, code="bad-layout"
        )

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
        raise UnsupportedError(f"cannot write {magic} version {version}, only {versions}")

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
