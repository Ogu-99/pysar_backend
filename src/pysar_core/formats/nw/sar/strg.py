"""Read and write NintendoWare archive strings and lookup trees.

read_strings() loads STRG names. build_trie() constructs name-search nodes for write_strings().
Item records reference strings by index while lookup trees map names to item IDs.
"""

import struct
from collections.abc import Sequence
from typing import Protocol

from pysar_core.binary import BinaryReader, BinaryWriter
from pysar_core.binary.structs import size_of
from pysar_core.errors import FormatError, WriteError
from pysar_core.formats.nw.common import (
    SIZED_REFERENCE_FORMAT,
    TABLE_COUNT_SIZE,
    ElementType,
    ItemType,
    Reference,
    SizedReference,
    make_item_id,
    point_reference,
    reserve_reference,
)
from pysar_core.formats.nw.sar.info import OPTION_STRING_ID, InfoBlock
from pysar_core.formats.string_trie import Node, StringTrie

TRIE_ALIGNMENT = 4
TRIE_HEADER_FORMAT = "II"


def read_strings(reader: BinaryReader, body: int) -> tuple[list[str], StringTrie]:
    table = Reference.read(reader, body).target(body, ElementType.SAR_STRING_TABLE)
    trie = Reference.read(reader, body + size_of(Reference)).target(body, ElementType.SAR_PATRICIA_TREE)
    count = reader.u32_at(table)
    first = table + TABLE_COUNT_SIZE
    references = reader.unpack_records_at(first, SIZED_REFERENCE_FORMAT, count)
    strings = []
    for type_id, offset, size in references:
        if type_id != ElementType.STRING or offset < 0:
            raise FormatError("the string table contains an invalid reference", code="bad-offset")
        data = reader.view_at(table + offset, size)
        text = BinaryReader(data).cstring()
        if len(text) + 1 != size:
            raise FormatError("a string does not match its declared size", code="bad-string")
        strings.append(text)

    root, node_count = reader.unpack_at(trie, TRIE_HEADER_FORMAT)
    nodes_start = trie + struct.calcsize("<" + TRIE_HEADER_FORMAT)
    node_size = size_of(Node)
    reader.check(nodes_start, node_count * node_size)
    nodes = [Node.read(reader, nodes_start + index * node_size) for index in range(node_count)]
    return strings, StringTrie(root, nodes)


class _WithOptions(Protocol):
    options: dict[int, int]


def build_trie(strings: list[str] | None, info: InfoBlock) -> StringTrie:
    if strings is None:
        return StringTrie.build([])

    kinds: list[tuple[ItemType, Sequence[_WithOptions]]] = [
        (ItemType.SOUND, info.sounds.items),
        (ItemType.SOUND_GROUP, info.sound_groups.items),
        (ItemType.BANK, info.banks.items),
        (ItemType.PLAYER, info.players.items),
        (ItemType.GROUP, info.groups.items),
        (ItemType.WAVE_ARCHIVE, info.wave_archives.items),
    ]
    entries = []
    for item_type, items in kinds:
        for index, item in enumerate(items):
            string_id = item.options.get(OPTION_STRING_ID)
            if string_id is None:
                continue

            if not 0 <= string_id < len(strings):
                raise WriteError(f"an item names string {string_id}, but there are {len(strings)}")

            name = strings[string_id].encode("ascii")
            entries.append((name, string_id, make_item_id(item_type, index)))

    return StringTrie.build(entries)


def write_strings(writer: BinaryWriter, strings: list[str], trie: StringTrie) -> None:
    body = writer.pos
    table_slot = reserve_reference(writer)
    trie_slot = reserve_reference(writer)

    point_reference(writer, table_slot, ElementType.SAR_STRING_TABLE, body)
    writer.u32(len(strings))

    offset = TABLE_COUNT_SIZE + len(strings) * size_of(SizedReference)
    for string in strings:
        size = len(string) + 1
        SizedReference(ElementType.STRING, offset, size).write(writer)
        offset += size

    for string in strings:
        writer.cstring(string)

    writer.align(TRIE_ALIGNMENT)
    point_reference(writer, trie_slot, ElementType.SAR_PATRICIA_TREE, body)
    writer.pack(TRIE_HEADER_FORMAT, trie.root, len(trie.nodes))
    for node in trie.nodes:
        node.write(writer)
