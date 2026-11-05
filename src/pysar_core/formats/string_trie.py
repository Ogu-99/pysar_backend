"""Build bitwise name-search trees for Nintendo sound archives.

StringTrie.build() constructs lookup nodes from names and their item values.
Format-specific writers encode the nodes using their own record layouts.
Branches test the first bit where candidate names differ.
"""

from dataclasses import dataclass
from typing import Self

from pysar_core.binary.structs import Struct, bool16, u16, u32
from pysar_core.errors import WriteError

NONE = 0xFFFFFFFF
LEAF_BIT = 0xFFFF


class Node(Struct, size=0x14):
    is_leaf: bool16 = False
    bit: u16 = LEAF_BIT
    left: u32 = NONE
    right: u32 = NONE
    string_id: u32 = NONE
    item_id: u32 = NONE


@dataclass(slots=True)
class StringTrie:
    root: int
    nodes: list[Node]

    @classmethod
    def build(cls, entries: list[tuple[bytes, int, int]]) -> Self:
        trie = cls(NONE, [])
        names: dict[int, bytes] = {}
        for name, string_id, item_id in entries:
            trie._insert(name, string_id, item_id, names)

        return trie

    def find(self, name: bytes) -> Node | None:
        if self.root == NONE:
            return None

        return self.nodes[self._find_leaf(name)]

    def _insert(self, name: bytes, string_id: int, item_id: int, names: dict[int, bytes]) -> None:
        leaf = len(self.nodes)
        self.nodes.append(Node(True, LEAF_BIT, NONE, NONE, string_id, item_id))
        names[leaf] = name

        if self.root == NONE:
            self.root = leaf
            return

        # Branch at the first differing bit from the closest existing name.
        bit = _first_different_bit(name, names[self._find_leaf(name)])

        # Insert before the first existing branch that tests a later bit.
        parent = NONE
        went_right = False
        current = self.root
        while not self.nodes[current].is_leaf and self.nodes[current].bit < bit:
            parent = current
            went_right = _test_bit(name, self.nodes[current].bit)
            current = self.nodes[current].right if went_right else self.nodes[current].left

        branch = len(self.nodes)
        if _test_bit(name, bit):
            self.nodes.append(Node(False, bit, current, leaf, NONE, NONE))
        else:
            self.nodes.append(Node(False, bit, leaf, current, NONE, NONE))

        if parent == NONE:
            self.root = branch
        elif went_right:
            self.nodes[parent].right = branch
        else:
            self.nodes[parent].left = branch

    def _find_leaf(self, name: bytes) -> int:
        index = self.root
        while not self.nodes[index].is_leaf:
            node = self.nodes[index]
            index = node.right if _test_bit(name, node.bit) else node.left

        return index


def _test_bit(name: bytes, bit: int) -> bool:
    byte = bit >> 3
    if byte >= len(name):
        return False

    return bool(name[byte] & (0x80 >> (bit & 7)))


def _first_different_bit(a: bytes, b: bytes) -> int:
    length = max(len(a), len(b))
    a = a.ljust(length, b"\0")
    b = b.ljust(length, b"\0")

    for i in range(length):
        difference = a[i] ^ b[i]
        if difference:
            return i * 8 + 8 - difference.bit_length()

    raise WriteError(f"the name {a!r} appears twice")
