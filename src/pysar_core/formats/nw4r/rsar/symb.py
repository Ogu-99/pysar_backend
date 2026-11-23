"""Read and write Wii archive names and lookup trees.

read_symb() loads SYMB strings and the search nodes for named items. write_symb() rebuilds the tables.
Archive item records refer to the strings by index.
"""

from dataclasses import field
from typing import TYPE_CHECKING

from pysar_core.binary import BinaryReader, BinaryWriter, align_up
from pysar_core.binary.structs import Count, Struct, offset_of, size_of, u32
from pysar_core.errors import FormatError, WriteError
from pysar_core.formats.nw4r.fields import Table
from pysar_core.formats.nw4r.rsar.info import NO_STRING
from pysar_core.formats.nw4r.rsar.versions import STRING_TRIES
from pysar_core.formats.string_trie import NONE, Node, StringTrie

if TYPE_CHECKING:
    from pysar_core.formats.nw4r.rsar.archive import Rsar

TRIE_ALIGNMENT = 4

TRIE_FIELDS = (
    ("sound", "sound_trie_offset"),
    ("player", "player_trie_offset"),
    ("group", "group_trie_offset"),
    ("bank", "bank_trie_offset"),
)


class _SymbolHeader(Struct, size=0x14):
    string_table_offset: u32 = 0
    sound_trie_offset: u32 = 0
    player_trie_offset: u32 = 0
    group_trie_offset: u32 = 0
    bank_trie_offset: u32 = 0


class _StringTable(Struct):
    string_offsets: Table[u32] = field(default_factory=list)


class _StoredTrie(Struct):
    root_index: u32 = NONE
    node_count = Count(u32, "nodes")
    nodes: list[Node] = field(default_factory=list)


def read_symb(reader: BinaryReader, body: int, rsar: "Rsar") -> None:
    header = _SymbolHeader()
    if STRING_TRIES.available_in(rsar.version):
        header = _SymbolHeader.read(reader, body)

    table = _StringTable.read(reader, body + header.string_table_offset)
    offsets = table.string_offsets
    rsar.strings = [reader.cstring_at(body + offset) for offset in offsets]

    trie_offsets = {name: getattr(header, header_field) for name, header_field in TRIE_FIELDS}
    for name, offset in trie_offsets.items():
        if offset:
            rsar.tries[name] = _read_trie(reader, body + offset, len(rsar.strings))

    stored_trie_offsets = [offset for offset in trie_offsets.values() if offset]
    if offsets and stored_trie_offsets:
        strings_end = offsets[-1] + len(rsar.strings[-1]) + 1
        first_tree = min(stored_trie_offsets)
        is_aligned = first_tree == align_up(strings_end, TRIE_ALIGNMENT)
        rsar.layout.aligned_tries = strings_end % TRIE_ALIGNMENT != 0 and is_aligned


def _read_trie(reader: BinaryReader, offset: int, string_count: int) -> StringTrie:
    stored = _StoredTrie.read(reader, offset)
    trie = StringTrie(stored.root_index, stored.nodes)
    if trie.root == NONE:
        return trie

    node_start = offset + offset_of(_StoredTrie, "nodes")
    visited: set[int] = set()
    active: set[int] = set()
    pending = [(trie.root, offset, False)]
    while pending:
        index, source_offset, leaving = pending.pop()
        if leaving:
            active.remove(index)
            visited.add(index)
            continue

        if index >= len(trie.nodes):
            raise FormatError(f"string trie node {index} doesn't exist", offset=source_offset, code="bad-reference")
        if index in active:
            raise FormatError("a string trie contains a cycle", offset=source_offset, code="bad-reference")
        if index in visited:
            continue

        node = trie.nodes[index]
        node_offset = node_start + index * size_of(Node)
        if node.is_leaf:
            if node.string_id >= string_count:
                raise FormatError(
                    f"string trie leaf refers to nonexistent string {node.string_id}",
                    offset=node_offset + offset_of(Node, "string_id"),
                    code="bad-reference",
                )
            visited.add(index)
            continue

        active.add(index)
        pending.append((index, source_offset, True))
        for field_name in ("right", "left"):
            child = getattr(node, field_name)
            pending.append((child, node_offset + offset_of(Node, field_name), False))

    return trie


def build_tries(rsar: "Rsar") -> dict[str, StringTrie]:
    if not STRING_TRIES.available_in(rsar.version):
        return {}

    def build(kind: str, string_ids: list[int]) -> StringTrie:
        entries = []
        for item_id, string_id in enumerate(string_ids):
            if string_id == NO_STRING:
                continue
            if not 0 <= string_id < len(rsar.strings):
                raise WriteError(f"the {kind} {item_id} refers to nonexistent string {string_id}")

            name = rsar.strings[string_id]
            try:
                encoded_name = name.encode("ascii")
            except UnicodeEncodeError as error:
                raise WriteError(f"the name {name!r} cannot be encoded as ASCII") from error

            if b"\0" in encoded_name:
                raise WriteError(f"the name {name!r} contains a zero byte")

            entries.append((encoded_name, string_id, item_id))

        return StringTrie.build(entries)

    return {
        "sound": build("sound", [sound.string_id for sound in rsar.sounds]),
        "player": build("player", [player.string_id for player in rsar.players]),
        "group": build("group", [group.string_id for group in rsar.groups]),
        "bank": build("bank", [bank.string_id for bank in rsar.banks]),
    }


def write_symb(writer: BinaryWriter, body: int, rsar: "Rsar") -> None:
    has_tries = STRING_TRIES.available_in(rsar.version)
    if has_tries:
        _SymbolHeader().write(writer)

    string_table_offset = writer.pos - body
    _StringTable([0] * len(rsar.strings)).write(writer)

    offsets = []
    for string in rsar.strings:
        offsets.append(writer.pos - body)
        writer.cstring(string)

    writer.write_at(body + string_table_offset, _StringTable(offsets).to_bytes())

    if has_tries:
        _write_tries(writer, body, string_table_offset, rsar)


def _write_tries(writer: BinaryWriter, body: int, string_table_offset: int, rsar: "Rsar") -> None:
    if rsar.layout.aligned_tries:
        writer.align(TRIE_ALIGNMENT, body)

    tries = build_tries(rsar)
    stored_trie_offsets = {}
    for name, header_field in TRIE_FIELDS:
        stored_trie_offsets[header_field] = writer.pos - body
        trie = tries[name]
        _StoredTrie(trie.root, trie.nodes).write(writer)

    header = _SymbolHeader(string_table_offset, **stored_trie_offsets)
    writer.write_at(body, header.to_bytes())
