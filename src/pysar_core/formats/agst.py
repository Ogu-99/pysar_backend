"""Read Alto group settings (AGST, .bagst).

A group setting file holds the mix groups that SLink calls name in their GroupName parameter. Groups form a tree of
folders and leaves, and each one sends its output to buses with a send volume. The other sections are BYML documents
keyed by preset name: manual ducking (MAND), pause targets (PASE) and biquad filter tables (BFIL).

read() returns the groups in file order with their tree links. Most fields of a group record are not understood yet
and are left out. The bus sends sit in a variable-length tail found by checking its block sizes against the record
end, because the fixed part before it varies in length.

    >>> settings = read(data)
    >>> [group.path for group in settings.groups][:2]
    ['Root', 'Root/Default']
"""

from dataclasses import dataclass, field

from pysar_core.binary import BinaryReader, Buffer
from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.formats import byml
from pysar_core.platform import ByteOrder

MAGIC = b"AGST"
VERSION = 10
# Group records start with their name and flags. The bus sends never begin before this offset.
SENDS_START = 180
# Sections that hold a BYML document after their tag and size
DOCUMENTS = {b"MAND": "ducking", b"PASE": "pauses", b"GCCD": "gccd", b"BFIL": "filters"}


@dataclass(frozen=True, slots=True)
class BusSend:
    bus: str
    volume: float


@dataclass(frozen=True, slots=True)
class Group:
    name: str
    folder: bool
    parent: int | None
    children: tuple[int, ...]
    sends: tuple[BusSend, ...]
    path: str


@dataclass(frozen=True, slots=True)
class GroupSettings:
    version: int
    groups: tuple[Group, ...]
    # BYML documents by DOCUMENTS name. Missing sections are absent.
    documents: dict[str, byml.Value] = field(default_factory=dict)

    def find(self, name: str) -> Group | None:
        return next((group for group in self.groups if group.name == name), None)

    def ducking_targets(self, name: str) -> list[tuple[str, dict[str, byml.Value]]]:
        """List the manual ducking presets that lower a group, with each preset's target entry."""
        return _targets(self.documents.get("ducking"), name)

    def pause_presets(self, name: str) -> list[str]:
        return [preset for preset, _ in _targets(self.documents.get("pauses"), name)]


def is_agst(data: Buffer) -> bool:
    return bytes(data[:4]) == MAGIC


def read(data: Buffer) -> GroupSettings:
    reader = BinaryReader(data, ByteOrder.LITTLE)
    if reader.bytes_at(0, 4) != MAGIC:
        raise FormatError(
            f"group settings magic must be {MAGIC!r}, got {reader.bytes_at(0, 4)!r}",
            code="bad-magic",
            where="the file header",
        )
    if reader.byte_order_at(4) is not ByteOrder.LITTLE:
        raise UnsupportedError("big-endian group settings are not supported", where="the file header")

    version, size = reader.unpack_at(6, "HI")
    if version != VERSION:
        raise UnsupportedError(
            f"group settings version {version} is not supported", code="unknown-version", where="the file header"
        )
    if size != reader.size:
        raise FormatError(
            f"group settings declare {size} bytes, supplied data has {reader.size}",
            code="truncated" if size > reader.size else "bad-layout",
            where="the file header",
        )

    sections = _sections(reader)
    if b"GRP " not in sections or b"STRG" not in sections:
        raise FormatError(
            f"group settings lack a GRP or STRG section, found {sorted(sections)!r}", code="missing-section"
        )

    strings = sections[b"STRG"]
    records = _records(reader, *sections[b"GRP "])
    names = [_string(reader, strings, reader.u32_at(start)) for start, _ in records]
    folders = [bool(reader.u32_at(start + 4)) for start, _ in records]
    parents: list[int | None] = [None] * len(records)
    children: list[list[int]] = [[] for _ in records]
    if b"TREE" in sections:
        _read_tree(reader, *sections[b"TREE"], parents, children)

    groups = []
    for index, (start, end) in enumerate(records):
        groups.append(
            Group(
                names[index],
                folders[index],
                parents[index],
                tuple(children[index]),
                _sends(reader, start, end),
                _path(names, parents, index),
            )
        )

    documents = {}
    for tag, name in DOCUMENTS.items():
        if tag in sections:
            start, end = sections[tag]
            documents[name] = byml.read(reader.view_at(start, end - start)).root
    return GroupSettings(version, tuple(groups), documents)


def _sections(reader: BinaryReader) -> dict[bytes, tuple[int, int]]:
    """Map each section tag to the byte range of its body."""
    found = {}
    offset = 0x28
    while offset + 8 <= reader.size:
        tag = reader.bytes_at(offset, 4)
        size = reader.u32_at(offset + 4)
        reader.check(offset + 8, size)
        found[tag] = (offset + 8, offset + 8 + size)
        offset = (offset + 8 + size + 3) & ~3
    return found


def _records(reader: BinaryReader, start: int, end: int) -> list[tuple[int, int]]:
    count = reader.u32_at(start)
    reader.check(start + 4, count * 4)
    starts = [reader.u32_at(start + 4 + index * 4) for index in range(count)]
    if starts != sorted(starts) or (starts and (starts[0] < start + 4 + count * 4 or starts[-1] >= end)):
        raise FormatError(f"group records must be ordered inside their section at 0x{start:X}", code="bad-layout")
    return list(zip(starts, [*starts[1:], end], strict=True))


def _string(reader: BinaryReader, strings: tuple[int, int], offset: int) -> str:
    start, end = strings
    if not 0 <= offset < end - start:
        raise FormatError(
            f"group name offset {offset} is outside the string table of {end - start} bytes", code="bad-offset"
        )
    return reader.cstring_at(start + offset, "utf-8")


def _read_tree(
    reader: BinaryReader, start: int, end: int, parents: list[int | None], children: list[list[int]]
) -> None:
    # The body starts with a reserved word. Each node is (subtree size, group index, child count) and its children
    # follow it depth first.
    def node(offset: int, parent: int | None, depth: int) -> int:
        if depth > len(parents):
            raise FormatError("the group tree is deeper than its group count", code="bad-reference")
        _, index, count = reader.unpack_at(offset, "3I")
        if index >= len(parents) or offset + 12 > end:
            raise FormatError(
                f"group tree node at 0x{offset:X} names group {index} of {len(parents)}", code="bad-reference"
            )
        parents[index] = parent
        if parent is not None:
            children[parent].append(index)
        offset += 12
        for _ in range(count):
            offset = node(offset, index, depth + 1)
        return offset

    node(start + 4, None, 0)


def _sends(reader: BinaryReader, start: int, end: int) -> tuple[BusSend, ...]:
    found = [
        sends for offset in range(start + SENDS_START, end, 4) if (sends := _sends_at(reader, offset, end)) is not None
    ]
    if len(found) != 1:
        raise UnsupportedError(f"group record at 0x{start:X} has {len(found)} candidate bus send blocks, expected 1")
    return found[0]


def _sends_at(reader: BinaryReader, offset: int, end: int) -> tuple[BusSend, ...] | None:
    """Read a bus send block at offset if it and the block after it end exactly at the record end."""
    if offset + 8 > end:
        return None
    size, count = reader.unpack_at(offset, "2I")
    body_end = offset + 4 + size
    if size % 4 or body_end + 4 > end or count * 8 + 4 > size:
        return None
    if body_end + 4 + reader.u32_at(body_end) != end:
        return None

    sends = []
    for index in range(count):
        entry = offset + 8 + index * 8
        relative, volume = reader.unpack_at(entry, "If")
        name_start = entry + relative
        if not offset + 8 + count * 8 <= name_start < body_end:
            return None
        terminator = bytes(reader.data[name_start:body_end]).find(b"\0")
        if terminator < 0:
            return None
        try:
            name = reader.bytes_at(name_start, terminator).decode("utf-8")
        except UnicodeDecodeError:
            return None
        sends.append(BusSend(name, volume))
    return tuple(sends)


def _path(names: list[str], parents: list[int | None], index: int) -> str:
    parts: list[str] = []
    current: int | None = index
    while current is not None and len(parts) <= len(names):
        parts.append(names[current])
        current = parents[current]
    return "/".join(reversed(parts))


def _targets(document: byml.Value, group: str) -> list[tuple[str, dict[str, byml.Value]]]:
    if not isinstance(document, dict):
        return []
    found: list[tuple[str, dict[str, byml.Value]]] = []
    for preset, value in document.items():
        targets = value.get("Targets") if isinstance(value, dict) else None
        found.extend(
            (preset, target)
            for target in (targets if isinstance(targets, list) else [])
            if isinstance(target, dict) and target.get("TargetGroupName") == group
        )
    return found
