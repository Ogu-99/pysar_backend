"""Read and write Nintendo RARC file archives.

read() reconstructs directory nodes and file entries. write() preserves supported payload order and alignment.
Layouts with unrepresentable gaps or links are rejected rather than rewritten differently.
"""

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Annotated

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, align_up
from pysar_core.binary.structs import Number, Reserved, Struct, size_of, u8, u16, u32
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats import yaz0
from pysar_core.platform import ByteOrder

MAGIC = b"RARC"
_Tag = Annotated[bytes, Number("4s")]


class _Header(Struct):
    magic: _Tag = MAGIC
    file_size: u32 = 0
    header_size: u32 = 0x20
    data_offset: u32 = 0
    data_size: u32 = 0
    mram_size: u32 = 0
    aram_size: u32 = 0
    reserved = Reserved(4)


class _Info(Struct):
    node_count: u32 = 0
    node_offset: u32 = 0
    entry_count: u32 = 0
    entry_offset: u32 = 0
    string_size: u32 = 0
    string_offset: u32 = 0
    next_file_id: u16 = 0
    synced_ids: u8 = 0
    reserved = Reserved(1)


class _FolderRecord(Struct):
    type: _Tag = b""
    name_offset: u32 = 0
    name_hash: u16 = 0
    entry_count: u16 = 0
    first_entry: u32 = 0


class _EntryRecord(Struct):
    file_id: u16 = 0
    name_hash: u16 = 0
    flags_and_name: u32 = 0
    data_offset: u32 = 0
    data_size: u32 = 0
    runtime_address = Reserved(4)

    @property
    def flags(self) -> int:
        return self.flags_and_name >> FLAGS_SHIFT

    @property
    def name_offset(self) -> int:
        return self.flags_and_name & NAME_OFFSET_MASK


HEADER_SIZE = size_of(_Header)
INFO_SIZE = size_of(_Info)
NODE_SIZE = size_of(_FolderRecord)
ENTRY_SIZE = size_of(_EntryRecord)

FILE = 0x01
FOLDER = 0x02
COMPRESSED = 0x04
LOAD_TO_MRAM = 0x10
LOAD_TO_ARAM = 0x20
LOAD_FROM_DVD = 0x40

YAZ0_COMPRESSED = 0x80
FLAGS_SHIFT = 24
NAME_OFFSET_MASK = (1 << FLAGS_SHIFT) - 1


ALIGNMENT = 0x20
NO_FILE_ID = 0xFFFF


FOLDER_SIZE = NODE_SIZE
NO_PARENT = 0xFFFFFFFF
ROOT_TYPE = b"ROOT"
TYPE_SIZE = 4


HERE = "."
PARENT = ".."
DOT_ENTRIES = 2
DOT_NAMES = {HERE: 0, PARENT: len(HERE) + 1}
NAME_ENCODING = "shift_jis"
HASH_MULTIPLIER = 3
HASH_MASK = 0xFFFF
SEPARATOR = "/"


@dataclass(slots=True)
class RarcFile:
    name: str
    data: bytes | memoryview
    flags: int = FILE | LOAD_TO_MRAM
    file_id: int = 0

    @property
    def compression(self) -> str | None:
        if not self.flags & COMPRESSED:
            return None

        return "Yaz0" if self.flags & YAZ0_COMPRESSED else "Yay0"

    def contents(self) -> bytes:
        compression = self.compression
        if compression is None:
            return bytes(self.data)

        if compression != "Yaz0":
            raise UnsupportedError(f"files compressed with {compression} aren't supported")

        return yaz0.decompress(self.data)


@dataclass(slots=True)
class RarcFolder:
    name: str
    entries: list["RarcFile | RarcFolder"] = field(default_factory=list)


@dataclass(slots=True)
class Rarc:
    root: RarcFolder = field(default_factory=lambda: RarcFolder(""))
    synced_ids: bool = True
    next_file_id: int | None = None

    def walk(self) -> Iterator[tuple[str, RarcFile]]:
        for node in _nodes(self.root):
            for entry in node.folder.entries:
                if isinstance(entry, RarcFile):
                    yield node.path + entry.name, entry

    def find(self, path: str) -> RarcFile | None:
        return next((file for found, file in self.walk() if found == path), None)

    def file_ids(self) -> list[tuple[int, RarcFile]]:
        if not self.synced_ids:
            return [(file.file_id, file) for _, file in self.walk()]

        numbered = []
        position = 0
        for node in _nodes(self.root):
            for entry in node.folder.entries:
                if isinstance(entry, RarcFile):
                    numbered.append((position, entry))

                position += 1

            position += DOT_ENTRIES

        return numbered

    def file_with_id(self, file_id: int) -> RarcFile | None:
        return next((file for found, file in self.file_ids() if found == file_id), None)


def name_hash(name: str) -> int:
    value = 0
    for byte in _encode_name(name):
        value = (value * HASH_MULTIPLIER + byte) & HASH_MASK

    return value


def is_rarc(data: Buffer) -> bool:
    return bytes(data[: len(MAGIC)]) == MAGIC


@dataclass(slots=True)
class _Node:
    folder: RarcFolder
    path: str
    parent: int


def _nodes(root: RarcFolder) -> list[_Node]:
    nodes: list[_Node] = []
    pending = [_Node(root, "", NO_PARENT)]
    visited: set[int] = set()
    while pending:
        node = pending.pop()
        if id(node.folder) in visited:
            raise WriteError("a RARC folder cannot appear more than once in its tree")

        visited.add(id(node.folder))
        index = len(nodes)
        nodes.append(node)
        pending.extend(
            _Node(entry, node.path + entry.name + SEPARATOR, index)
            for entry in reversed(node.folder.entries)
            if isinstance(entry, RarcFolder)
        )

    return nodes


@dataclass(slots=True)
class _Tables:
    reader: BinaryReader
    string_reader: BinaryReader
    nodes: list[_FolderRecord]
    entries: list[_EntryRecord]
    string_start: int
    string_size: int
    data_start: int
    data_size: int
    synced_ids: bool


def read(data: Buffer) -> Rarc:
    if not is_rarc(data):
        raise FormatError("not a RARC: it doesn't start with RARC", code="bad-magic", where="the file header")

    reader = BinaryReader(data, ByteOrder.BIG)
    header = _Header.read(reader, 0)
    if header.header_size != HEADER_SIZE:
        raise UnsupportedError(
            f"rarcs with a header of 0x{header.header_size:X} bytes aren't supported",
            code="bad-layout",
            where="the file header",
        )

    if header.file_size != reader.size:
        raise FormatError(
            f"the RARC says it's {header.file_size} bytes, but has {reader.size}",
            code="truncated" if header.file_size > reader.size else "bad-layout",
            where="the file header",
        )

    info = _Info.read(reader, HEADER_SIZE)
    node_start = HEADER_SIZE + info.node_offset
    entry_start = HEADER_SIZE + info.entry_offset
    string_start = HEADER_SIZE + info.string_offset
    data_start = HEADER_SIZE + header.data_offset
    reader.check(node_start, info.node_count * NODE_SIZE)
    reader.check(entry_start, info.entry_count * ENTRY_SIZE)
    reader.check(string_start, info.string_size)
    reader.check(data_start, header.data_size)
    tables = _Tables(
        reader=reader,
        string_reader=BinaryReader(reader.view_at(0, string_start + info.string_size)),
        nodes=[_FolderRecord.read(reader, node_start + index * NODE_SIZE) for index in range(info.node_count)],
        entries=[_EntryRecord.read(reader, entry_start + index * ENTRY_SIZE) for index in range(info.entry_count)],
        string_start=string_start,
        string_size=info.string_size,
        data_start=data_start,
        data_size=header.data_size,
        synced_ids=bool(info.synced_ids),
    )
    root = _read_folders(tables)
    rarc = Rarc(root, bool(info.synced_ids), info.next_file_id)
    if info.next_file_id == _default_next_file_id(rarc):
        rarc.next_file_id = None

    _check_layout(reader, rarc)
    return rarc


def _read_folders(tables: _Tables) -> RarcFolder:
    if not tables.nodes:
        raise FormatError("the RARC has no root folder", code="missing-section")

    root = _read_folder(tables, 0)
    pending = [(0, NO_PARENT, root)]
    visited = {0}
    while pending:
        index, parent, folder = pending.pop()
        node = tables.nodes[index]
        end = node.first_entry + node.entry_count - DOT_ENTRIES
        for position in range(node.first_entry, end):
            entry = tables.entries[position]
            name = _string(tables, entry.name_offset)
            if entry.name_hash != name_hash(name):
                raise UnsupportedError(
                    f"rarc file {name!r} has hash 0x{entry.name_hash:X}, expected 0x{name_hash(name):X}"
                )

            if not entry.flags & FOLDER:
                folder.entries.append(_read_file(tables, position, name))
                continue

            target = entry.data_offset
            if target >= len(tables.nodes):
                raise FormatError(
                    f"rarc node index {target} is outside its table of {len(tables.nodes)} nodes", code="bad-reference"
                )
            if target in visited:
                raise FormatError(f"rarc node {target} is referenced more than once", code="bad-reference")

            child = _read_child_folder(tables, entry, name)
            visited.add(target)
            folder.entries.append(child)
            pending.append((target, index, child))

        _check_dot_entry(tables, end, HERE, index)
        _check_dot_entry(tables, end + 1, PARENT, parent)

    if len(visited) != len(tables.nodes):
        raise FormatError("the RARC has nodes that no folder leads to", code="bad-reference")
    return root


def _read_child_folder(tables: _Tables, entry: _EntryRecord, name: str) -> RarcFolder:
    if name in DOT_NAMES or entry.flags != FOLDER or entry.file_id != NO_FILE_ID:
        raise UnsupportedError(
            f"unsupported RARC folder {name!r} with flags 0x{entry.flags:X} and file ID {entry.file_id}"
        )

    child = _read_folder(tables, entry.data_offset)
    if child.name != name or entry.data_size != FOLDER_SIZE:
        raise UnsupportedError(f"rarc folder {name!r} disagrees with node {entry.data_offset}", code="bad-reference")
    return child


def _read_folder(tables: _Tables, index: int) -> RarcFolder:
    node = tables.nodes[index]
    name = _string(tables, node.name_offset)
    expected = ROOT_TYPE if index == 0 else _node_type(name)
    if node.type != expected or node.name_hash != name_hash(name):
        raise UnsupportedError(f"rarc folder {name!r} has unsupported type {node.type!r} or a mismatched hash")

    if node.entry_count < DOT_ENTRIES or node.first_entry + node.entry_count > len(tables.entries):
        raise FormatError(
            f"rarc folder {name!r} entries {node.first_entry}..{node.first_entry + node.entry_count} are out of bounds",
            code="bad-reference",
        )

    return RarcFolder(name)


def _read_file(tables: _Tables, position: int, name: str) -> RarcFile:
    entry = tables.entries[position]
    if not entry.flags & FILE:
        raise UnsupportedError(f"rarc entries with the flags 0x{entry.flags:02X} aren't supported")

    if tables.synced_ids and entry.file_id != position:
        raise UnsupportedError(
            f"rarc file {name!r} has ID {entry.file_id}, expected entry index {position} for synced IDs"
        )

    if entry.data_offset + entry.data_size > tables.data_size:
        raise FormatError(
            f"rarc file {name!r} ends at {entry.data_offset + entry.data_size}, data size is {tables.data_size}",
            code="bad-offset",
        )

    data = tables.reader.view_at(tables.data_start + entry.data_offset, entry.data_size)
    return RarcFile(name, data, entry.flags, entry.file_id)


def _check_dot_entry(tables: _Tables, position: int, name: str, target: int) -> None:
    entry = tables.entries[position]
    if _string(tables, entry.name_offset) != name or entry.flags != FOLDER:
        raise UnsupportedError('rarc folders that don\'t end with "." and ".." aren\'t supported')

    if entry.data_offset != target:
        raise FormatError(
            f"rarc entry {name!r} references node {entry.data_offset}, expected {target}", code="bad-reference"
        )


def _string(tables: _Tables, offset: int) -> str:
    if not 0 <= offset < tables.string_size:
        raise FormatError("a name of the RARC is outside its strings", offset=offset, code="bad-offset")

    return tables.string_reader.cstring_at(tables.string_start + offset, NAME_ENCODING)


def _check_layout(reader: BinaryReader, rarc: Rarc) -> None:
    try:
        metadata, files, file_size = _layout(rarc)
    except WriteError as error:
        raise UnsupportedError("the RARC's layout cannot be reproduced") from error

    if reader.view_at(0, len(metadata)) != metadata:
        raise UnsupportedError("rarc metadata differs from the supported layout")

    end = len(metadata)
    for start, data in files:
        if any(reader.view_at(end, start - end)):
            raise UnsupportedError("nonzero padding between file payloads in RARC", offset=end, code="bad-value")

        end = start + len(data)

    if any(reader.view_at(end, file_size - end)):
        raise UnsupportedError(f"rarc has {reader.size - end} unexpected bytes after its files")


def write(rarc: Rarc) -> bytes:
    metadata, files, file_size = _layout(rarc)
    writer = BinaryWriter(ByteOrder.BIG)
    writer.write(metadata)
    for start, data in files:
        writer.zeros(start - writer.pos)
        writer.write(data)

    writer.zeros(file_size - writer.pos)
    return writer.getvalue()


def _layout(rarc: Rarc) -> tuple[bytes, list[tuple[int, Buffer]], int]:
    nodes = _nodes(rarc.root)
    _check_files(nodes)
    strings, name_offsets = _string_table(nodes)
    entries, files, data_size = _entry_table(rarc, nodes, name_offsets)

    node_table = BinaryWriter(ByteOrder.BIG)
    first = 0
    for index, node in enumerate(nodes):
        kind = ROOT_TYPE if index == 0 else _node_type(node.folder.name)
        count = len(node.folder.entries) + DOT_ENTRIES
        name = (name_offsets[id(node.folder)], name_hash(node.folder.name))
        _FolderRecord(kind, *name, count, first).write(node_table)
        first += count

    node_offset = align_up(INFO_SIZE, ALIGNMENT)
    entry_offset = node_offset + align_up(len(node_table), ALIGNMENT)
    string_offset = entry_offset + align_up(len(entries), ALIGNMENT)
    string_size = align_up(len(strings), ALIGNMENT)
    data_offset = string_offset + string_size
    size = HEADER_SIZE + data_offset + data_size
    next_file_id = rarc.next_file_id

    if next_file_id is None:
        next_file_id = _default_next_file_id(rarc)

    metadata = BinaryWriter(ByteOrder.BIG)

    _Header(file_size=size, data_offset=data_offset, data_size=data_size, mram_size=data_size).write(metadata)
    _Info(
        node_count=len(nodes),
        node_offset=node_offset,
        entry_count=first,
        entry_offset=entry_offset,
        string_size=string_size,
        string_offset=string_offset,
        next_file_id=next_file_id,
        synced_ids=int(rarc.synced_ids),
    ).write(metadata)
    for offset, table in (
        (node_offset, node_table.getvalue()),
        (entry_offset, entries),
        (string_offset, strings),
        (data_offset, b""),
    ):
        metadata.zeros(HEADER_SIZE + offset - metadata.pos)
        metadata.write(table)

    data_start = HEADER_SIZE + data_offset
    file_positions = [(data_start + start, data) for start, data in files]
    return metadata.getvalue(), file_positions, size


def _entry_table(
    rarc: Rarc, nodes: list[_Node], name_offsets: dict[int, int]
) -> tuple[bytes, list[tuple[int, Buffer]], int]:
    node_indices = {id(node.folder): index for index, node in enumerate(nodes)}
    writer = BinaryWriter(ByteOrder.BIG)
    files: list[tuple[int, Buffer]] = []
    data_end = 0

    for index, node in enumerate(nodes):
        for entry in node.folder.entries:
            name = (entry.name, name_offsets[id(entry)])
            if isinstance(entry, RarcFolder):
                target = node_indices[id(entry)]
                _write_entry(writer, NO_FILE_ID, *name, FOLDER, target, FOLDER_SIZE)
                continue

            start = align_up(data_end, ALIGNMENT)
            size = len(entry.data)
            file_id = writer.pos // ENTRY_SIZE if rarc.synced_ids else entry.file_id
            _write_entry(writer, file_id, *name, entry.flags, start, size)
            files.append((start, entry.data))
            data_end = start + size

        for dot, target in ((HERE, index), (PARENT, node.parent)):
            name = (dot, DOT_NAMES[dot])
            _write_entry(writer, NO_FILE_ID, *name, FOLDER, target, FOLDER_SIZE)

    return writer.getvalue(), files, align_up(data_end, ALIGNMENT)


def _write_entry(
    writer: BinaryWriter, file_id: int, name: str, name_offset: int, flags: int, start: int, size: int
) -> None:
    if name_offset > NAME_OFFSET_MASK:
        raise WriteError(f"the name {name!r} exceeds the RARC's 24-bit name offsets")

    flags_and_name = flags << FLAGS_SHIFT | name_offset
    _EntryRecord(file_id, name_hash(name), flags_and_name, start, size).write(writer)


def _string_table(nodes: list[_Node]) -> tuple[bytes, dict[int, int]]:
    strings = bytearray()
    for name in DOT_NAMES:
        strings += _encode_name(name) + b"\0"

    offsets: dict[int, int] = {}
    for node in nodes:
        items: list[RarcFile | RarcFolder] = [node.folder]
        items += [entry for entry in node.folder.entries if isinstance(entry, RarcFile)]
        for item in items:
            offsets[id(item)] = len(strings)
            strings += _encode_name(item.name) + b"\0"

    return bytes(strings), offsets


def _check_files(nodes: list[_Node]) -> None:
    visited: set[int] = set()
    for node in nodes:
        for file in node.folder.entries:
            if not isinstance(file, RarcFile):
                continue
            path = node.path + file.name

            if id(file) in visited:
                raise WriteError(f"the RARC file {path!r} appears more than once")

            visited.add(id(file))
            if not 0 <= file.flags <= 0xFF or file.flags & (FILE | FOLDER) != FILE:
                raise WriteError(f"unsupported RARC file flags 0x{file.flags:X} for {path!r}")

            elsewhere = file.flags & (LOAD_TO_ARAM | LOAD_FROM_DVD)
            if elsewhere or not file.flags & LOAD_TO_MRAM:
                raise UnsupportedError(f"rarc file {path!r} does not load into MRAM")


def _default_next_file_id(rarc: Rarc) -> int:
    if rarc.synced_ids:
        nodes = _nodes(rarc.root)
        return sum(len(node.folder.entries) + DOT_ENTRIES for node in nodes)

    return max((file.file_id for _, file in rarc.walk()), default=-1) + 1


def _node_type(name: str) -> bytes:
    return (_encode_name(name).upper() + b" " * TYPE_SIZE)[:TYPE_SIZE]


def _encode_name(name: str) -> bytes:
    if "\0" in name:
        raise WriteError(f"the RARC name {name!r} contains a null character")
    try:
        return name.encode(NAME_ENCODING)
    except UnicodeEncodeError as error:
        raise WriteError(f"the name {name!r} can't be written in Shift-JIS") from error
