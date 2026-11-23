"""Read and write Nintendo DARC file containers.

read() reconstructs the folder tree and file alignment. write() lays out those entries while preserving supported
payload ordering. Names are UTF-16 and folder parents are entry indexes.
"""

from dataclasses import dataclass, field
from typing import Annotated, NamedTuple

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, align_up, largest_alignment
from pysar_core.binary.structs import Number, Struct, size_of, u16, u32
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.platform import ByteOrder

MAGIC = b"darc"
VERSION = 0x01000000
BOM_OFFSET = 4
FOLDER = 0x01
FOLDER_SHIFT = 24
NAME_POSITION_MASK = (1 << FOLDER_SHIFT) - 1

NAME_ENCODINGS = {ByteOrder.LITTLE: "utf-16-le", ByteOrder.BIG: "utf-16-be"}
NAME_END = b"\0\0"
CHARACTER_SIZE = 2

MAX_FILE_ALIGNMENT = 0x80
SEPARATOR = "/"


class _Header(Struct):
    magic: Annotated[bytes, Number("4s")] = MAGIC
    byte_order_mark: u16 = 0xFEFF
    header_size: u16 = 0x1C
    version: u32 = VERSION
    file_size: u32 = 0
    entries_offset: u32 = 0x1C
    table_size: u32 = 0
    data_offset: u32 = 0


class _FolderEntry(Struct):
    name_and_kind: u32 = 0
    parent_index: u32 = 0
    end_index: u32 = 0


class _FileEntry(Struct):
    name_and_kind: u32 = 0
    data_offset: u32 = 0
    data_size: u32 = 0


HEADER_SIZE = size_of(_Header)
ENTRY_SIZE = size_of(_FileEntry)


@dataclass(slots=True)
class DarcEntry:
    name: str
    # The root entry uses its own index as its parent.
    parent: int = 0
    # Folder entries have no payload.
    data: bytes | memoryview | None = None
    # Reading infers power-of-two alignment up to MAX_FILE_ALIGNMENT.
    alignment: int = MAX_FILE_ALIGNMENT


@dataclass(slots=True)
class Darc:
    entries: list[DarcEntry] = field(default_factory=lambda: [DarcEntry("")])
    byte_order: ByteOrder = ByteOrder.LITTLE
    data_alignment: int = MAX_FILE_ALIGNMENT
    data_order: list[int] | None = None

    def path_of(self, index: int) -> str:
        names = []
        while index != 0:
            names.append(self.entries[index].name)
            index = self.entries[index].parent

        return SEPARATOR.join(reversed(names))


def is_darc(data: Buffer) -> bool:
    return bytes(data[: len(MAGIC)]) == MAGIC


def read(data: Buffer) -> Darc:
    if not is_darc(data):
        raise FormatError("not a darc file", code="bad-magic", where="the file header")

    reader = BinaryReader(data)
    reader.byte_order = reader.byte_order_at(BOM_OFFSET)
    header = _Header.read(reader, 0)
    if header.version != VERSION:
        raise UnsupportedError(
            f"darcs of version 0x{header.version:08X} aren't supported", code="unknown-version", where="the file header"
        )

    if header.header_size != HEADER_SIZE or header.entries_offset != HEADER_SIZE:
        raise UnsupportedError(
            "darcs with entries that don't follow the 0x1C-byte header aren't supported",
            code="bad-layout",
            where="the file header",
        )

    if header.file_size != reader.size:
        raise FormatError(
            f"the darc says it's {header.file_size} bytes, but has {reader.size}",
            code="truncated" if header.file_size > reader.size else "bad-layout",
            where="the file header",
        )

    reader.check(header.entries_offset, header.table_size)
    table_end = header.entries_offset + header.table_size

    if table_end > header.data_offset:
        raise FormatError("the darc's entry and name table overlaps its file data", code="bad-layout")

    if header.table_size < ENTRY_SIZE:
        raise FormatError("the darc has no root folder entry", code="missing-section")

    entries, starts = _read_entries(reader, header)

    order = sorted(starts, key=starts.__getitem__)
    data_order = None if order == sorted(order) else order

    alignment = largest_alignment(header.data_offset)

    darc = Darc(entries, reader.byte_order, alignment, data_order)
    _check_layout(reader, darc)

    return darc


def _read_entries(reader: BinaryReader, header: _Header) -> tuple[list[DarcEntry], dict[int, int]]:
    table = header.entries_offset
    table_end = table + header.table_size
    root = _FolderEntry.read(reader, table)

    if root.name_and_kind >> FOLDER_SHIFT != FOLDER or root.parent_index != 0:
        raise FormatError("the darc's first entry must be its root folder", offset=table, code="bad-layout")

    count = root.end_index
    names_start = table + count * ENTRY_SIZE
    if count == 0 or names_start > table_end:
        raise FormatError("the darc's entries don't fit their table", offset=table, code="bad-count")

    entries = []
    starts = {}

    folders: list[tuple[int, int]] = []
    for index in range(count):
        while folders and folders[-1][1] == index:
            folders.pop()

        offset = table + index * ENTRY_SIZE
        name_and_kind = reader.u32_at(offset)
        name_offset = name_and_kind & NAME_POSITION_MASK
        name = _read_name(reader, names_start + name_offset, table_end)
        parent = folders[-1][0] if folders else 0
        kind = name_and_kind >> FOLDER_SHIFT

        if kind == FOLDER:
            folder = _FolderEntry.read(reader, offset)
            parent_end = folders[-1][1] if folders else count

            if folder.parent_index != parent or not index < folder.end_index <= parent_end:
                raise FormatError("a folder of the darc is out of order", offset=offset, code="bad-reference")

            entries.append(DarcEntry(name, parent))
            folders.append((index, folder.end_index))
        elif kind == 0:
            file = _FileEntry.read(reader, offset)
            if file.data_offset < header.data_offset:
                raise FormatError("a darc file points into its metadata", offset=offset, code="bad-offset")

            payload = reader.view_at(file.data_offset, file.data_size)
            alignment = largest_alignment(file.data_offset, MAX_FILE_ALIGNMENT)
            entries.append(DarcEntry(name, parent, payload, alignment))

            starts[index] = file.data_offset
        else:
            raise UnsupportedError(f"darc entry kind 0x{kind:02X} isn't supported", offset=offset, code="bad-value")

    return entries, starts


def _check_layout(reader: BinaryReader, darc: Darc) -> None:
    try:
        head, files = _layout(darc)
    except WriteError as error:
        raise UnsupportedError("the darc's layout cannot be reproduced") from error

    if reader.view_at(0, len(head)) != head:
        raise UnsupportedError("darc metadata differs from the supported layout")

    end = len(head)
    for file in files:
        if any(reader.view_at(end, file.start - end)):
            raise UnsupportedError("nonzero padding between file payloads in DARC", offset=end, code="bad-value")

        end = file.start + len(file.data)


def _read_name(reader: BinaryReader, start: int, table_end: int) -> str:
    if start % CHARACTER_SIZE:
        raise FormatError("a darc name isn't aligned to a UTF-16 character", offset=start, code="bad-string")

    end = start
    while end + CHARACTER_SIZE <= table_end:
        if reader.bytes_at(end, CHARACTER_SIZE) == NAME_END:
            break
        end += CHARACTER_SIZE
    else:
        raise FormatError("a darc name isn't terminated within its name table", offset=start, code="bad-string")

    encoding = NAME_ENCODINGS[reader.byte_order]
    try:
        return reader.bytes_at(start, end - start).decode(encoding)
    except UnicodeDecodeError as error:
        raise FormatError("a name in the darc isn't UTF-16", offset=start, code="bad-string") from error


def write(darc: Darc) -> bytes:
    head, files = _layout(darc)
    writer = BinaryWriter(darc.byte_order)
    writer.write(head)
    for file in files:
        writer.zeros(file.start - writer.pos)
        writer.write(file.data)

    return writer.getvalue()


class _PlacedFile(NamedTuple):
    entry_index: int
    start: int
    data: bytes | memoryview


def _layout(darc: Darc) -> tuple[bytes, list[_PlacedFile]]:
    folder_ends = _folder_ends(darc.entries)

    names, name_positions = _name_table(darc.entries, darc.byte_order)
    table_size = len(darc.entries) * ENTRY_SIZE + len(names)
    names_end = HEADER_SIZE + table_size

    if darc.data_alignment <= 0:
        raise WriteError(f"darc data alignment must be positive, got {darc.data_alignment}")

    if darc.data_alignment & (darc.data_alignment - 1):
        raise WriteError(f"darc data alignment must be a power of two, got {darc.data_alignment}")

    data_start = align_up(names_end, darc.data_alignment)
    files = _placed_files(darc, data_start)
    size = files[-1].start + len(files[-1].data) if files else names_end

    writer = BinaryWriter(darc.byte_order)
    _Header(file_size=size, table_size=table_size, data_offset=data_start).write(writer)
    starts = {file.entry_index: file.start for file in files}
    for index, entry in enumerate(darc.entries):
        position = name_positions[index]
        if entry.data is None:
            flagged = FOLDER << FOLDER_SHIFT | position
            _FolderEntry(flagged, entry.parent, folder_ends[index]).write(writer)
        else:
            _FileEntry(position, starts[index], len(entry.data)).write(writer)

    writer.write(names)
    return writer.getvalue(), files


def _name_table(entries: list[DarcEntry], byte_order: ByteOrder) -> tuple[bytes, list[int]]:
    encoding = NAME_ENCODINGS[byte_order]
    names = bytearray()
    positions = []
    for entry in entries:
        if len(names) > NAME_POSITION_MASK:
            raise WriteError("the darc's name offsets don't fit in 24 bits")
        if "\0" in entry.name:
            raise WriteError(f"darc name {entry.name!r} contains a zero character")

        positions.append(len(names))
        try:
            names += entry.name.encode(encoding) + NAME_END
        except UnicodeEncodeError as error:
            raise WriteError(f"darc name {entry.name!r} cannot be encoded as UTF-16") from error

    return bytes(names), positions


def _placed_files(darc: Darc, data_start: int) -> list[_PlacedFile]:
    files = [i for i, entry in enumerate(darc.entries) if entry.data is not None]
    order = darc.data_order

    if order is None:
        order = files
    elif sorted(order) != files:
        raise WriteError("the data order of the darc doesn't name every file once")

    placed = []
    position = data_start
    for index in order:
        entry = darc.entries[index]
        assert entry.data is not None
        if entry.alignment <= 0:
            raise WriteError(f"darc file {entry.name!r} alignment must be positive, got {entry.alignment}")
        if entry.alignment & (entry.alignment - 1) or entry.alignment > MAX_FILE_ALIGNMENT:
            raise WriteError(
                f"darc {entry.name!r} needs power-of-two alignment up to {MAX_FILE_ALIGNMENT}, got {entry.alignment}"
            )

        position = align_up(position, entry.alignment)
        placed.append(_PlacedFile(index, position, entry.data))
        position += len(entry.data)

    return placed


def _folder_ends(entries: list[DarcEntry]) -> list[int]:
    if not entries or entries[0].data is not None or entries[0].parent != 0:
        raise WriteError("a darc must start with a root folder whose parent is 0")

    ends = [len(entries)] * len(entries)
    folders = [0]
    for index, entry in enumerate(entries[1:], 1):
        while folders and folders[-1] != entry.parent:
            ends[folders.pop()] = index

        if not folders:
            raise WriteError(f"darc entry {index} has parent {entry.parent} outside its open folders")

        if entry.data is None:
            folders.append(index)
    return ends
