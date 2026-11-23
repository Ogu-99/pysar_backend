"""Read and write Nintendo SARC file archives.

read() resolves hash-table entries to names and payloads. write() emits supported file ordering and alignment.
Unnamed entries retain their stored hashes.
"""

from dataclasses import dataclass, field
from itertools import pairwise
from typing import Annotated

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, align_up, largest_alignment
from pysar_core.binary.structs import Count, Number, Struct, offset_of, size_of, u16, u32
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.platform import ByteOrder

MAGIC = b"SARC"
VERSION = 0x0100
SFAT_MAGIC = b"SFAT"
SFNT_MAGIC = b"SFNT"

HASH_KEY = 0x65
HASH_MASK = 0xFFFFFFFF

NAMED = 0x01
NAMED_SHIFT = 24
NAME_POSITION_MASK = (1 << NAMED_SHIFT) - 1
NAME_ALIGNMENT = 4
NAME_ENCODING = "utf-8"

MAX_FILE_ALIGNMENT = 0x2000


class _ArchiveHeader(Struct):
    magic: Annotated[bytes, Number("4s")] = MAGIC
    header_size: u16 = 0x14
    byte_order_mark: u16 = 0xFEFF
    file_size: u32 = 0
    data_offset: u32 = 0
    version: u16 = VERSION
    reserved: u16 = 0


class _FileNode(Struct):
    name_hash: u32 = 0
    name_attributes: u32 = 0
    data_start: u32 = 0
    data_end: u32 = 0


class _FileTable(Struct):
    magic: Annotated[bytes, Number("4s")] = SFAT_MAGIC
    header_size: u16 = 0x0C
    file_count = Count(u16, "nodes")
    hash_key: u32 = HASH_KEY
    nodes: list[_FileNode] = field(default_factory=list)


class _NameTableHeader(Struct):
    magic: Annotated[bytes, Number("4s")] = SFNT_MAGIC
    header_size: u16 = 8
    reserved: u16 = 0


HEADER_SIZE = size_of(_ArchiveHeader)
BOM_OFFSET = offset_of(_ArchiveHeader, "byte_order_mark")
SFAT_SIZE = offset_of(_FileTable, "nodes")
NODE_SIZE = size_of(_FileNode)
SFNT_SIZE = size_of(_NameTableHeader)


@dataclass(slots=True)
class SarcFile:
    name: str | None
    data: bytes | memoryview
    alignment: int = 1
    name_hash: int = 0


@dataclass(slots=True)
class Sarc:
    files: list[SarcFile] = field(default_factory=list)
    byte_order: ByteOrder = ByteOrder.BIG
    hash_key: int = HASH_KEY
    data_alignment: int | None = None

    def find(self, name: str) -> SarcFile | None:
        return next((file for file in self.files if file.name == name), None)


def name_hash(name: str, key: int = HASH_KEY) -> int:
    if "\0" in name:
        raise WriteError(f"sarc file name contains a NUL character: {name!r}")
    try:
        encoded = name.encode(NAME_ENCODING)
    except UnicodeEncodeError as error:
        raise WriteError(f"the SARC file name {name!r} cannot be encoded as UTF-8") from error

    value = 0
    for byte in encoded:
        value = (value * key + byte) & HASH_MASK

    return value


def is_sarc(data: Buffer) -> bool:
    return bytes(data[: len(MAGIC)]) == MAGIC


def read(data: Buffer) -> Sarc:
    if not is_sarc(data):
        raise FormatError("not a SARC: it doesn't start with SARC", code="bad-magic", where="the file header")

    reader = BinaryReader(data)
    reader.byte_order = reader.byte_order_at(BOM_OFFSET)
    header = _read_header(reader)
    metadata = BinaryReader(reader.view_at(0, header.data_offset), reader.byte_order)
    file_table = _read_file_table(metadata)
    nodes = file_table.nodes
    sfnt_offset = HEADER_SIZE + SFAT_SIZE + len(nodes) * NODE_SIZE
    name_table = _NameTableHeader.read(metadata, sfnt_offset)

    if name_table.magic != SFNT_MAGIC or name_table.header_size != SFNT_SIZE:
        raise FormatError("the SARC lacks its SFNT", offset=sfnt_offset, code="missing-section", where="the SFNT")

    if header.reserved or name_table.reserved:
        raise UnsupportedError("sarcs with reserved bytes that aren't zero aren't supported", code="bad-value")

    names, names_end = _read_names(metadata, sfnt_offset + SFNT_SIZE, nodes)
    files = _read_files(reader, nodes, names, header.data_offset, file_table.hash_key)
    _check_zeros(metadata, names_end, metadata.size, "between file names and payloads")
    sarc = Sarc(files, reader.byte_order, file_table.hash_key, largest_alignment(header.data_offset))

    starts = [header.data_offset + node.data_start for node in nodes]
    if _file_offsets(files, names_end, sarc.data_alignment) != (header.data_offset, starts):
        raise UnsupportedError(f"sarc file alignment cannot be reproduced from data offset 0x{header.data_offset:X}")

    return sarc


def _read_header(reader: BinaryReader) -> _ArchiveHeader:
    header = _ArchiveHeader.read(reader, 0)
    if header.version != VERSION:
        raise UnsupportedError(
            f"sarcs of version 0x{header.version:04X} aren't supported", code="unknown-version", where="the file header"
        )

    if header.header_size != HEADER_SIZE:
        raise UnsupportedError(
            f"sarcs with a header of 0x{header.header_size:X} bytes aren't supported",
            code="bad-layout",
            where="the file header",
        )

    if header.file_size != reader.size:
        raise FormatError(
            f"the SARC says it's {header.file_size} bytes, but has {reader.size}",
            code="truncated" if header.file_size > reader.size else "bad-layout",
            where="the file header",
        )

    return header


def _read_file_table(reader: BinaryReader) -> _FileTable:
    table = _FileTable.read(reader, HEADER_SIZE)
    if table.magic != SFAT_MAGIC or table.header_size != SFAT_SIZE:
        raise FormatError("the SARC lacks its SFAT", offset=HEADER_SIZE, code="missing-section", where="the SFAT")

    if any(left.name_hash > right.name_hash for left, right in pairwise(table.nodes)):
        raise UnsupportedError("sarc files are not sorted by name hash", offset=HEADER_SIZE + SFAT_SIZE)

    return table


def _read_files(
    reader: BinaryReader, nodes: list[_FileNode], names: list[str | None], data_start: int, key: int
) -> list[SarcFile]:
    files = []
    end = data_start
    for node, name in zip(nodes, names, strict=True):
        position = data_start + node.data_start
        if not end <= position <= data_start + node.data_end <= reader.size:
            raise FormatError("the files of the SARC overlap or go past its end", code="bad-layout", where="the SFAT")

        if name is not None and name_hash(name, key) != node.name_hash:
            raise UnsupportedError(
                f"sarc file {name!r} has hash 0x{node.name_hash:X}, expected 0x{name_hash(name, key):X}"
            )

        _check_zeros(reader, end, position, "between file payloads")
        data = reader.view_at(position, node.data_end - node.data_start)
        alignment = largest_alignment(position, MAX_FILE_ALIGNMENT)
        files.append(SarcFile(name, data, alignment, node.name_hash))
        end = data_start + node.data_end

    if end != reader.size:
        raise UnsupportedError("sarcs with data after their files aren't supported")

    return files


def _read_names(reader: BinaryReader, names_start: int, nodes: list[_FileNode]) -> tuple[list[str | None], int]:
    names: list[str | None] = []
    position = names_start
    for node in nodes:
        attributes = node.name_attributes
        if attributes >> NAMED_SHIFT != NAMED:
            if attributes:
                raise UnsupportedError(f"unnamed SARC files require zero name attributes, got 0x{attributes:X}")

            names.append(None)
            continue

        stored = names_start + (attributes & NAME_POSITION_MASK) * NAME_ALIGNMENT
        if stored != position:
            raise UnsupportedError(f"sarc name starts at 0x{stored:X}, expected 0x{position:X}")

        name = reader.cstring_at(stored, NAME_ENCODING)
        names.append(name)
        name_end = stored + len(name.encode(NAME_ENCODING)) + 1
        position = align_up(name_end, NAME_ALIGNMENT)
        _check_zeros(reader, name_end, position, "between file names")

    return names, position


def _check_zeros(reader: BinaryReader, start: int, end: int, where: str) -> None:
    if any(reader.view_at(start, end - start)):
        raise UnsupportedError(f"nonzero SARC padding {where}", code="bad-value")


def write(sarc: Sarc) -> bytes:
    key = sarc.hash_key
    files = sorted(sarc.files, key=lambda file: _hash_of(file, key))

    names, attributes = _write_names(files)
    names_end = HEADER_SIZE + SFAT_SIZE + len(files) * NODE_SIZE + SFNT_SIZE
    names_end += len(names)

    data_start, starts = _file_offsets(files, names_end, sarc.data_alignment)
    size = starts[-1] + len(files[-1].data) if files else data_start

    writer = BinaryWriter(sarc.byte_order)
    _ArchiveHeader(file_size=size, data_offset=data_start).write(writer)
    nodes = [
        _FileNode(_hash_of(file, key), attribute, start - data_start, start - data_start + len(file.data))
        for file, start, attribute in zip(files, starts, attributes, strict=True)
    ]

    _FileTable(hash_key=key, nodes=nodes).write(writer)
    _NameTableHeader().write(writer)
    writer.write(names)

    for file, start in zip(files, starts, strict=True):
        writer.zeros(start - writer.pos)
        writer.write(file.data)

    writer.zeros(size - writer.pos)
    return writer.getvalue()


def _write_names(files: list[SarcFile]) -> tuple[bytes, list[int]]:
    writer = BinaryWriter()
    attributes = []
    for file in files:
        if file.name is None:
            attributes.append(0)
            continue

        name_position = writer.pos // NAME_ALIGNMENT

        if name_position > NAME_POSITION_MASK:
            raise WriteError("the SARC name table exceeds the 24-bit name offset range")

        attributes.append(NAMED << NAMED_SHIFT | name_position)
        writer.cstring(file.name, NAME_ENCODING)
        writer.align(NAME_ALIGNMENT)

    return writer.getvalue(), attributes


def _hash_of(file: SarcFile, key: int) -> int:
    return file.name_hash if file.name is None else name_hash(file.name, key)


def _file_offsets(files: list[SarcFile], names_end: int, data_alignment: int | None) -> tuple[int, list[int]]:
    for file in files:
        if file.alignment <= 0:
            raise WriteError(f"sarc file alignment must be positive, got {file.alignment}")

        if file.alignment & (file.alignment - 1) or file.alignment > MAX_FILE_ALIGNMENT:
            raise WriteError(
                f"sarc file alignment must be a power of two up to 0x{MAX_FILE_ALIGNMENT:X}, got {file.alignment}"
            )

    if data_alignment is None:
        data_alignment = max((file.alignment for file in files), default=1)

    if data_alignment <= 0:
        raise WriteError(f"sarc data alignment must be positive, got {data_alignment}")

    if data_alignment & (data_alignment - 1):
        raise WriteError(f"sarc data alignment must be a power of two, got {data_alignment}")

    data_start = align_up(names_end, data_alignment)
    starts = []
    position = data_start
    for file in files:
        position = align_up(position, file.alignment)
        starts.append(position)
        position += len(file.data)

    return data_start, starts
