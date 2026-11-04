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
from pysar_core.versions import Feature, Version, VersionRange, by_family

KIND = "GRP"
VERSIONS = by_family(
    {
        Family.CTR: VersionRange(Version(1, 0), Version(1, 1)),
        Family.CAFE: VersionRange(Version(0, 1), Version(0, 1)),
    }
)

INFX_BLOCK = Feature(
    "the items a group was made from",
    since={Family.CTR: Version(1, 1), Family.CAFE: Version(0, 1)},
)

BLOCK_TYPES = (
    ElementType.GRP_INFO_BLOCK,
    ElementType.GRP_FILE_BLOCK,
    ElementType.GRP_INFX_BLOCK,
)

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
    """A file of the group."""

    TYPE: ClassVar[int] = ElementType.GRP_ITEM_INFO

    # The file's index in the sound archive's file table.
    file_id: u32 = 0
    # Where FILE holds the file, from FILE + 8, and its size. A file the
    # group links to has a null reference.
    embedded_item_info: SizedReference = field(default_factory=SizedReference)


class _InfoBlockBody(Struct):
    """The body of the INFO block."""

    reference_table_of_group_item_info: RefTable[_GroupItemInfo] = field(
        default_factory=list
    )


class GroupItemInfoEx(Struct, size=8):
    """An item of the sound archive that a group was made from."""

    TYPE: ClassVar[int] = ElementType.GRP_ITEM_INFO_EX

    # The item's ID, with its type in the highest byte, see ItemType. Some
    # groups hold the invalid ID instead. Seen in Mario Kart 7.
    item_id: u32 = INVALID_ID
    # What to load of the item, see LoadFlag.
    load_flag: u32 = LoadFlag.ALL


class _InfoExBlockBody(Struct):
    """The body of the INFX block."""

    reference_table_of_group_item_info_ex: RefTable[GroupItemInfoEx] = field(
        default_factory=list
    )


@dataclass(slots=True)
class GroupItem:
    """A file of a group, embedded or linked."""

    # The file's index in the sound archive's file table.
    file_id: int = 0
    # The bytes of the embedded file, None for a file the group links to,
    # which the sound archive stores itself. Read files are views of the
    # group's data, which they don't copy.
    file: bytes | memoryview | None = None


@dataclass(slots=True)
class Group:
    """A group file: the files of a group, and the items they come from."""

    # The files in the order of INFO. The game tells from the first one
    # whether to load the files from the group or from the sound archive, so
    # Nintendo's tools never mix embedded and linked files.
    items: list[GroupItem] = field(default_factory=list)
    # The items of the INFX block, which version 1.0 doesn't have. A group
    # that links to its files loads them through these.
    archive_items: list[GroupItemInfoEx] = field(default_factory=list)
    # Depends on whether another file follows the group in its sound archive.
    end_padding: EndPadding = EndPadding.NONE
    platform: Platform = Platform.THREE_DS
    version: Version = VERSIONS[Family.CTR].newest


#
# Reading
#


def read(data: Buffer) -> Group:
    """Read a group from the bytes of a file."""
    reader = BinaryReader(data)
    # The file size can count padding to 0x20 that the file doesn't hold
    header = FileHeader.read(reader, KIND, unstored=BLOCK_ALIGNMENT - 1)
    header.require_version(VERSIONS)
    check_block_types(header, BLOCK_TYPES)
    items = []
    for file_id, location in _item_locations(reader, header):
        file = None if location is None else reader.view_at(*location)
        items.append(GroupItem(file_id, file))

    archive_items = _read_archive_items(reader, header)
    end_padding = _end_padding(reader, header.file_size)
    return Group(items, archive_items, end_padding, header.platform, header.version)


def embedded_files(data: Buffer) -> list[tuple[int, int] | None]:
    """Return where a group file holds each of its files, and their sizes.

    The positions count from the start of the group file. Files that the
    group links to have None.
    """
    reader = BinaryReader(data)
    header = FileHeader.read(reader, KIND, unstored=BLOCK_ALIGNMENT - 1)
    header.require_version(VERSIONS)
    check_block_types(header, BLOCK_TYPES)
    return [location for _, location in _item_locations(reader, header)]


def _item_locations(
    reader: BinaryReader, header: FileHeader
) -> list[tuple[int, tuple[int, int] | None]]:
    """Return the file ID of each item, and where FILE holds the file.

    That's its position and size, or None for a file the group links to.
    """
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


def _read_archive_items(
    reader: BinaryReader, header: FileHeader
) -> list[GroupItemInfoEx]:
    """Read the items of the INFX block, which version 1.0 lacks.

    See INFX_BLOCK for the versions that have it.
    """
    block = header.find_block(ElementType.GRP_INFX_BLOCK)
    expected = INFX_BLOCK.available_in(header.version)
    if (block is not None) != expected:
        state = "without" if expected else "with"
        files = f"{header.magic} version {header.version} files"
        raise UnsupportedError(f"{files} {state} an INFX block are not supported")

    if block is None:
        return []

    contents = block_body(reader, block, "INFX", unstored=BLOCK_ALIGNMENT - 1)
    body = _InfoExBlockBody.read(contents, 0)
    return body.reference_table_of_group_item_info_ex


def _end_padding(reader: BinaryReader, file_size: int) -> EndPadding:
    """Return how the file pads its last block, given the size it states."""
    # An INFX block starts at a multiple of 0x20 and holds 0x0C bytes and 0x10
    # per item, so only padding ends it at a multiple of 0x20. A 1.0 file
    # whose FILE block happens to end there reads as stored padding, which
    # writes the same bytes.
    if file_size % BLOCK_ALIGNMENT:
        return EndPadding.NONE

    if reader.size < file_size:
        return EndPadding.UNSTORED

    return EndPadding.STORED


#
# Writing
#


@dataclass(frozen=True, slots=True)
class _Block:
    """A block being written, whose size is known once the next one starts."""

    type_id: int
    start: int
    # The size in the block's own header.
    size: Slot


def write(group: Group) -> bytes:
    """Return the bytes of a file with the given group."""
    parts, _ = write_parts(group)
    return bytes(parts)


def write_parts(group: Group) -> tuple[Parts, list[tuple[int, int] | None]]:
    """Return a file with the group in parts, and where it holds its files.

    The parts keep the files as they are, which can be all of an archive's
    files. Where they are is given like embedded_files() gives it.
    """
    version = group.version.of(family_of(group.platform))
    has_infx_block = INFX_BLOCK.available_in(version)
    if group.archive_items and not has_infx_block:
        raise unstored_error("Group.archive_items", INFX_BLOCK, version)

    writer = BinaryWriter(group.platform.byte_order)
    # INFO and FILE, and INFX, the last of the blocks, from version 1.1 on
    block_count = len(BLOCK_TYPES) if has_infx_block else len(BLOCK_TYPES) - 1
    header = write_file_header(writer, group.platform, KIND, version, block_count)
    references = _file_references(group.items)

    info_block = _begin_block(writer, "INFO", ElementType.GRP_INFO_BLOCK)
    infos = [
        _GroupItemInfo(item.file_id, reference)
        for item, reference in zip(group.items, references, strict=True)
    ]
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

    # A group without embedded files still has the zeros before the first one
    writer.zeros(max(0, file_block.start + FIRST_FILE - writer.pos))
    blocks = [info_block, file_block]

    if has_infx_block:
        blocks.append(_begin_block(writer, "INFX", ElementType.GRP_INFX_BLOCK))
        _InfoExBlockBody(group.archive_items).write(writer)

    _end_blocks(writer, header, blocks, _end_of_file(writer, group.end_padding))
    return writer.parts(), locations


def _file_references(items: list[GroupItem]) -> list[SizedReference]:
    """Return where FILE holds each embedded file, from FILE + 8.

    A file the group links to gets a null reference.
    """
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
    """Pad the previous block to 0x20, and start a new one.

    The padding belongs to the previous block, which ends where the new one
    starts.
    """
    writer.align(BLOCK_ALIGNMENT)
    start = writer.pos
    writer.write(magic.encode("ascii"))
    return _Block(type_id, start, writer.reserve("I"))


def _end_of_file(writer: BinaryWriter, padding: EndPadding) -> int:
    """Pad the last block, and return where the file ends.

    With unstored padding, the file ends after the bytes written.
    """
    if padding is EndPadding.UNSTORED:
        return align_up(writer.pos, BLOCK_ALIGNMENT)

    if padding is EndPadding.STORED:
        writer.align(BLOCK_ALIGNMENT)

    return writer.pos


def _end_blocks(
    writer: BinaryWriter, header: HeaderSlots, blocks: list[_Block], end: int
) -> None:
    """Fill in the sizes of the blocks and the file.

    Each block ends where the next one starts, and the last one at end.
    """
    starts = [block.start for block in blocks]
    ends = [*starts[1:], end]
    for slot, block, block_end in zip(header.blocks, blocks, ends, strict=True):
        size = block_end - block.start
        writer.fill(block.size, size)
        point_sized_reference(writer, slot, block.type_id, 0, block.start, size)

    writer.fill(header.file_size, end)
