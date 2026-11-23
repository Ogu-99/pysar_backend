"""Locate executable sections in DOL files and GameCube disc images.

read() exposes DOL sections by their loaded addresses. read_disc_dol() extracts the executable from a raw or CISO disc.
Section reads translate memory addresses back to file offsets.
"""

import struct
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from pysar_core.binary import Buffer
from pysar_core.errors import FormatError

TEXT_SECTIONS = 7
DATA_SECTIONS = 11
SECTIONS = TEXT_SECTIONS + DATA_SECTIONS
HEADER_SIZE = 0x100

HEADER_FORMAT = f">{SECTIONS}I{SECTIONS}I{SECTIONS}I"

DOL_OFFSET_AT = 0x420
GAMECUBE_MAGIC_AT = 0x1C
GAMECUBE_MAGIC = 0xC2339F3D
GAME_ID_SIZE = 6

CISO_MAGIC = b"CISO"
CISO_HEADER_SIZE = 0x8000
CISO_MAP_AT = 8

DISC_SUFFIXES = (".iso", ".gcm", ".ciso")


@dataclass(frozen=True, slots=True)
class Section:
    offset: int
    address: int
    size: int
    text: bool = False


@dataclass(frozen=True, slots=True)
class Dol:
    data: bytes
    sections: tuple[Section, ...]

    def read(self, address: int, size: int) -> bytes | None:
        if size < 0:
            raise ValueError("the number of DOL bytes to read cannot be negative")

        for section in self.sections:
            start = address - section.address
            if start >= 0 and start + size <= section.size:
                place = section.offset + start
                return self.data[place : place + size]

        return None

    def words(self, address: int, count: int) -> tuple[int, ...] | None:
        data = self.read(address, 4 * count)
        return None if data is None else struct.unpack(f">{count}I", data)

    def data_words(self) -> Iterator[tuple[int, tuple[int, ...]]]:
        for section in self.sections:
            if not section.text and section.size >= 4:
                end = section.offset + section.size // 4 * 4
                chunk = self.data[section.offset : end]
                yield section.address, struct.unpack(f">{len(chunk) // 4}I", chunk)


def read(data: Buffer) -> Dol:
    data = bytes(data)
    if len(data) < HEADER_SIZE:
        raise FormatError("the DOL is shorter than its header", code="truncated")

    values = struct.unpack_from(HEADER_FORMAT, data)
    offsets = values[:SECTIONS]
    addresses = values[SECTIONS : 2 * SECTIONS]
    sizes = values[2 * SECTIONS :]
    sections = []
    places = zip(offsets, addresses, sizes, strict=True)
    for index, (offset, address, size) in enumerate(places):
        if not size:
            continue

        if offset + size > len(data):
            raise FormatError("a section of the DOL lies past its end", code="bad-offset")

        sections.append(Section(offset, address, size, index < TEXT_SECTIONS))

    return Dol(data, tuple(sections))


def dol_size(header: Buffer) -> int:
    if len(header) < HEADER_SIZE:
        raise FormatError("the DOL header is incomplete", code="truncated")

    values: tuple[int, ...] = struct.unpack_from(HEADER_FORMAT, bytes(header))
    offsets, sizes = values[:SECTIONS], values[2 * SECTIONS :]
    ends = [offset + size for offset, size in zip(offsets, sizes, strict=True) if size]
    return max([HEADER_SIZE, *ends])


class _Disc:
    def __init__(self, file: BinaryIO) -> None:
        self.file = file
        file.seek(0)
        start = file.read(CISO_HEADER_SIZE)
        self.block_size = 0
        self.blocks: list[int | None] = []
        if start[: len(CISO_MAGIC)] == CISO_MAGIC:
            if len(start) != CISO_HEADER_SIZE:
                raise FormatError("the CISO header is incomplete", code="truncated")

            self.block_size = int.from_bytes(start[4:8], "little")
            if not self.block_size:
                raise FormatError("the CISO has no block size", code="bad-value")

            stored = 0
            for flag in start[CISO_MAP_AT:]:
                self.blocks.append(stored if flag else None)
                stored += 1 if flag else 0

    def read(self, offset: int, size: int) -> bytes:
        if not self.block_size:
            self.file.seek(offset)
            return self.file.read(size)

        parts = []
        while size > 0:
            block, within = divmod(offset, self.block_size)
            length = min(size, self.block_size - within)
            index = self.blocks[block] if block < len(self.blocks) else None
            if index is None:
                parts.append(bytes(length))
            else:
                self.file.seek(CISO_HEADER_SIZE + index * self.block_size + within)
                data = self.file.read(length)
                if len(data) != length:
                    raise FormatError(f"ciso block {block} is incomplete", code="truncated")
                parts.append(data)

            offset += length
            size -= length

        return b"".join(parts)


def read_disc_dol(path: Path) -> tuple[str, bytes] | None:
    try:
        with path.open("rb") as file:
            disc = _Disc(file)
            header = disc.read(0, DOL_OFFSET_AT + 4)
            magic = int.from_bytes(header[GAMECUBE_MAGIC_AT : GAMECUBE_MAGIC_AT + 4])
            if magic != GAMECUBE_MAGIC:
                return None

            game_id = header[:GAME_ID_SIZE].decode("ascii", "replace")
            offset = int.from_bytes(header[DOL_OFFSET_AT : DOL_OFFSET_AT + 4])
            size = dol_size(disc.read(offset, HEADER_SIZE))
            data = disc.read(offset, size)
            if len(data) != size:
                raise FormatError("the disc's DOL is incomplete", code="truncated")
            return game_id, data
    except (OSError, FormatError, struct.error):
        return None
