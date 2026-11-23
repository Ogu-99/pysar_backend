"""Read and write NintendoWare resource group files.

read() loads embedded files or links to archive-owned files. embedded_files() reports their byte ranges without
constructing editable models. write_parts() retains borrowed payload views to avoid copying large archives.

INFX records request archive items on versions that support them. Padding may be supplied by a containing archive.
A group without INFX reads as one that requests nothing, like the game reads it. Its load_list_missing flag says so.
"""

import enum
from dataclasses import dataclass, field
from typing import ClassVar

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, Parts, Slot, align_up
from pysar_core.binary.structs import Struct, u32, unstored_error
from pysar_core.errors import UnsupportedError
from pysar_core.formats.nw.common import (
    BLOCK_ALIGNMENT,
    BLOCK_HEADER_SIZE,
    INVALID_ID,
    ElementType,
    FileHeader,
    HeaderSlots,
    SizedReference,
    aligned_starts,
    block_body,
    check_block_types,
    family_of,
    point_sized_reference,
    write_file_header,
)
from pysar_core.formats.nw.fields import RefTable
from pysar_core.platform import Family, Platform
from pysar_core.versions import Feature, Version, VersionRange, by_platform, family_versions

KIND = "GRP"
PLATFORM_VERSIONS = by_platform(
    {Family.CTR: VersionRange(Version(1, 0), Version(1, 1)), Family.CAFE: VersionRange(Version(0, 1), Version(0, 1))}
)
VERSIONS = family_versions(PLATFORM_VERSIONS)

INFX_BLOCK = Feature("the items a group was made from", since={Family.CTR: Version(1, 1), Family.CAFE: Version(0, 1)})

BLOCK_TYPES = (ElementType.GRP_INFO_BLOCK, ElementType.GRP_FILE_BLOCK, ElementType.GRP_INFX_BLOCK)

FILE_ALIGNMENT = 0x20
FIRST_FILE = 0x20


class LoadFlag(enum.IntFlag):
    SEQ = 1 << 0
    WSD = 1 << 1
    BANK = 1 << 2
    WARC = 1 << 3
    ALL = 0xFFFFFFFF


class EndPadding(enum.Enum):
    NONE = "none"
    UNSTORED = "unstored"
    STORED = "stored"


class _GroupItemInfo(Struct, size=0x10):
    TYPE: ClassVar[int] = ElementType.GRP_ITEM_INFO

    file_id: u32 = 0
    # Offsets start eight bytes into FILE. A null reference links to archive-owned file data.
    embedded_item_info: SizedReference = field(default_factory=SizedReference)


class _InfoBlockBody(Struct):
    reference_table_of_group_item_info: RefTable[_GroupItemInfo] = field(default_factory=list)


class GroupItemInfoEx(Struct, size=8):
    """Identify an archive item and the resources to load for it."""

    TYPE: ClassVar[int] = ElementType.GRP_ITEM_INFO_EX

    # The high byte identifies ItemType. Mario Kart 7 also stores the invalid-ID sentinel here.
    item_id: u32 = INVALID_ID
    load_flag: u32 = LoadFlag.ALL


class _InfoExBlockBody(Struct):
    reference_table_of_group_item_info_ex: RefTable[GroupItemInfoEx] = field(default_factory=list)


@dataclass(slots=True)
class GroupItem:
    """Keep an embedded file view or a link to archive-owned data."""

    file_id: int = 0
    # None links to archive-owned data. Embedded payloads borrow views of the input buffer.
    file: bytes | memoryview | None = None


@dataclass(slots=True)
class Group:
    """Keep group files and optional archive-item loading requests."""

    # The first entry selects embedded or archive-owned loading for the whole group. Keep the two forms separate.
    items: list[GroupItem] = field(default_factory=list)
    # INFX is absent in version 1.0. Later linked groups use it to request archive items.
    archive_items: list[GroupItemInfoEx] = field(default_factory=list)
    # An archive can supply alignment bytes after the group instead of storing them inside it.
    end_padding: EndPadding = EndPadding.NONE
    platform: Platform = Platform.THREE_DS
    version: Version = VERSIONS[Family.CTR].newest
    # The version has INFX but the file left it out. Writing adds the block back.
    load_list_missing: bool = False


def read(data: Buffer) -> Group:
    """Parse group metadata and borrow views of embedded file payloads."""
    reader = BinaryReader(data)
    # The declared size can include 0x20 alignment bytes supplied by the containing archive.
    header = FileHeader.read(reader, KIND, unstored=BLOCK_ALIGNMENT - 1)
    header.require_version(PLATFORM_VERSIONS)
    check_block_types(header, BLOCK_TYPES)
    items = []
    for file_id, location in _item_locations(reader, header):
        file = None if location is None else reader.view_at(*location)
        items.append(GroupItem(file_id, file))

    archive_items = _read_archive_items(reader, header)
    end_padding = _end_padding(reader, header.file_size)
    missing = archive_items is None
    return Group(items, archive_items or [], end_padding, header.platform, header.version, missing)


def embedded_files(data: Buffer) -> list[tuple[int, int] | None]:
    """Locate file payloads without constructing group records.

    Returns:
        File IDs paired with byte offset and size. Offsets start at the group file header. Linked files use None.
    """
    reader = BinaryReader(data)
    header = FileHeader.read(reader, KIND, unstored=BLOCK_ALIGNMENT - 1)
    header.require_version(PLATFORM_VERSIONS)
    check_block_types(header, BLOCK_TYPES)
    return [location for _, location in _item_locations(reader, header)]


def _item_locations(reader: BinaryReader, header: FileHeader) -> list[tuple[int, tuple[int, int] | None]]:
    info_block = header.require_block(ElementType.GRP_INFO_BLOCK)
    file_block = header.require_block(ElementType.GRP_FILE_BLOCK)

    info = _InfoBlockBody.read(block_body(reader, info_block, "INFO"), 0)
    files = block_body(reader, file_block, "FILE", unstored=BLOCK_ALIGNMENT - 1)
    locations = []
    for item_info in info.reference_table_of_group_item_info:
        reference = item_info.embedded_item_info
        start = reference.resolve(0)
        location = None
        if start is not None:
            files.check(start, reference.size)
            location = (file_block.offset + BLOCK_HEADER_SIZE + start, reference.size)
        locations.append((item_info.file_id, location))

    return locations


def _read_archive_items(reader: BinaryReader, header: FileHeader) -> list[GroupItemInfoEx] | None:
    """Read INFX requests when the file version includes that block.

    Returns:
        None when the version has INFX but the file leaves it out. The game then loads nothing extra.
    """
    block = header.find_block(ElementType.GRP_INFX_BLOCK)
    expected = INFX_BLOCK.available_in(header.version)
    if block is not None and not expected:
        raise UnsupportedError(f"unexpected INFX block for {header.magic!r} version {header.version}")

    if block is None:
        return None if expected else []

    contents = block_body(reader, block, "INFX", unstored=BLOCK_ALIGNMENT - 1)
    body = _InfoExBlockBody.read(contents, 0)
    return body.reference_table_of_group_item_info_ex


def _end_padding(reader: BinaryReader, file_size: int) -> EndPadding:
    """Determine whether final alignment bytes are stored inside the group."""
    # INFX stores 0x0C header bytes plus 0x10 per item. A 0x20-aligned end therefore includes padding.
    # Version 1.0 has no INFX. Treat an aligned FILE end as stored padding to preserve its bytes.
    if file_size % BLOCK_ALIGNMENT:
        return EndPadding.NONE

    if reader.size < file_size:
        return EndPadding.UNSTORED

    return EndPadding.STORED


@dataclass(frozen=True, slots=True)
class _Block:
    type_id: int
    start: int
    size: Slot


def write(group: Group) -> bytes:
    """Serialize the group as one contiguous byte string."""
    parts, _ = write_parts(group)
    return bytes(parts)


def write_parts(group: Group) -> tuple[Parts, list[tuple[int, int] | None]]:
    """Serialize group metadata without copying embedded payloads.

    Returns:
        File parts and file locations in the same form as embedded_files(). Payload parts retain their input buffers.
    """
    version = group.version.of(family_of(group.platform))
    has_infx_block = INFX_BLOCK.available_in(version)
    if group.archive_items and not has_infx_block:
        raise unstored_error("Group.archive_items", INFX_BLOCK, version)

    writer = BinaryWriter(group.platform.byte_order)
    block_count = len(BLOCK_TYPES) if has_infx_block else len(BLOCK_TYPES) - 1
    header = write_file_header(writer, group.platform, KIND, version, block_count)
    references = _file_references(group.items)

    info_block = _begin_block(writer, "INFO", ElementType.GRP_INFO_BLOCK)
    infos = [_GroupItemInfo(item.file_id, reference) for item, reference in zip(group.items, references, strict=True)]
    _InfoBlockBody(infos).write(writer)

    file_block = _begin_block(writer, "FILE", ElementType.GRP_FILE_BLOCK)
    body = writer.pos
    locations: list[tuple[int, int] | None] = []
    for item, reference in zip(group.items, references, strict=True):
        if item.file is None:
            locations.append(None)
            continue

        writer.zeros(body + reference.offset - writer.pos)
        locations.append((writer.pos, len(item.file)))
        writer.attach(item.file)

    # Even a linked-only group retains the alignment bytes before the first possible embedded file.
    writer.zeros(max(0, file_block.start + FIRST_FILE - writer.pos))
    blocks = [info_block, file_block]

    if has_infx_block:
        blocks.append(_begin_block(writer, "INFX", ElementType.GRP_INFX_BLOCK))
        _InfoExBlockBody(group.archive_items).write(writer)

    _end_blocks(writer, header, blocks, _end_of_file(writer, group.end_padding))
    return writer.parts(), locations


def _file_references(items: list[GroupItem]) -> list[SizedReference]:
    sizes = [len(item.file) for item in items if item.file is not None]
    starts = iter(aligned_starts(sizes, FIRST_FILE, FILE_ALIGNMENT))
    references = []
    for item in items:
        if item.file is None:
            references.append(SizedReference())
        else:
            start = next(starts)
            reference = SizedReference(ElementType.BYTE_STREAM, start, len(item.file))
            references.append(reference)

    return references


def _begin_block(writer: BinaryWriter, magic: str, type_id: int) -> _Block:
    """Align the new block to 0x20 bytes. Alignment bytes belong to the previous block."""
    writer.align(BLOCK_ALIGNMENT)
    start = writer.pos
    writer.write(magic.encode("ascii"))
    return _Block(type_id, start, writer.reserve("I"))


def _end_of_file(writer: BinaryWriter, padding: EndPadding) -> int:
    """Finish the last block. Omit trailing bytes when the containing archive supplies alignment."""
    if padding is EndPadding.UNSTORED:
        return align_up(writer.pos, BLOCK_ALIGNMENT)

    if padding is EndPadding.STORED:
        writer.align(BLOCK_ALIGNMENT)

    return writer.pos


def _end_blocks(writer: BinaryWriter, header: HeaderSlots, blocks: list[_Block], end: int) -> None:
    starts = [block.start for block in blocks]
    ends = [*starts[1:], end]
    for slot, block, block_end in zip(header.blocks, blocks, ends, strict=True):
        size = block_end - block.start
        writer.fill(block.size, size)
        point_sized_reference(writer, slot, block.type_id, 0, block.start, size)

    writer.fill(header.file_size, end)
