"""Lay out NintendoWare archive files and embedded groups for saving.

FileBlock assigns file-table locations while serializing the FILE block.
Externally located groups retain their declared positions even when the
archive ends before their bytes.
"""

from typing import TYPE_CHECKING, TypeGuard

from pysar_core.binary import BinaryWriter, Parts
from pysar_core.errors import WriteError
from pysar_core.formats import FileKind
from pysar_core.formats.nw import grp, sar
from pysar_core.formats.nw.common import (
    BLOCK_HEADER_SIZE,
    NULL_TYPE,
    ElementType,
    SizedReference,
)
from pysar_core.formats.nw.grp import EndPadding, GroupItemInfoEx
from pysar_core.formats.nw.sar import (
    ExternalFileInfo,
    FileInfo,
    IdTable,
    InternalFileInfo,
)
from pysar_core.model.files import Serialized, SoundFile, StoredFile, WaveArchive
from pysar_core.model.items import Group, GroupFile, describe
from pysar_core.model.nw.common import Ids, groups_using_files
from pysar_core.model.nw.layout import CutGroup, Layout, layout_of, listed_groups

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


class FileBlock:
    """Point shared files to their first stored copy."""

    def __init__(self, archive: "SoundArchive", ids: Ids, layout: Layout) -> None:
        self.archive = archive
        self.ids = ids
        self.layout = layout
        self.cut_groups = {id(cut.group): cut for cut in layout.cut_groups}
        self.users = groups_using_files(archive)
        self.serialized = Serialized()
        self.locations: dict[int, SizedReference] = {}

    def lay_out(self) -> tuple[list[FileInfo], Parts, int | None]:
        """Return file entries, FILE body parts and the declared uncut size.

        The body excludes the eight-byte FILE header.
        """
        entries = self.stored_entries()

        data = BinaryWriter()
        data.zeros(sar.FIRST_FILE - BLOCK_HEADER_SIZE)
        cut_start = None
        for entry in entries:
            # The FILE block and its files share archive-relative alignment.
            data.align(sar.FILE_ALIGNMENT, -BLOCK_HEADER_SIZE)
            cut = self.cut_groups.get(id(entry))
            if cut is not None:
                cut_start = data.pos if cut_start is None else cut_start
                data.attach(self.cut_group(cut, data.pos))
                continue

            if _ships(entry):
                # File-table locations must match the separate group file even
                # though its bytes are omitted from the archive.
                cut_start = data.pos if cut_start is None else cut_start
                padding = shipped_padding(self.layout, entry)
                data.attach(self.group_file(entry, data.pos, padding))
                continue

            if cut_start is not None:
                raise WriteError(f"cannot save {describe(entry)} after a group that the archive is cut off before")

            if isinstance(entry, Group):
                last = entry is entries[-1]
                padding = EndPadding.NONE if last else EndPadding.UNSTORED
                data.attach(self.group_file(entry, data.pos, padding))
            else:
                stored = self.serialized.data(entry)
                self.place(entry, ElementType.BYTE_STREAM, data.pos, len(stored))
                data.attach(stored)

        files = [self.file_info(entry) for entry in self.ids.file_table]
        if cut_start is None:
            return files, data.parts(), None

        return files, data.parts().cut(cut_start), BLOCK_HEADER_SIZE + data.pos

    def files_after_cut(self) -> list[GroupFile]:
        after: list[GroupFile] = []
        cut = False
        for entry in self.stored_entries():
            if id(entry) in self.cut_groups or _ships(entry):
                cut = True
            elif cut and not isinstance(entry, Group):
                after.append(entry)

        return after

    def stored_entries(self) -> list[GroupFile | Group]:
        # Embedded files belong to their first stored group's slot.
        embedded = {
            id(entry.file)
            for group in self.archive.groups
            if group.stored and not group.linked
            for entry in group.items
            if entry.copy is None
        }
        # Files supplied by external groups keep their loaded null locations.
        nowhere = self.layout.null_locations
        embedded |= {
            id(entry.file)
            for group in self.archive.groups
            if group.external_path is not None
            for entry in group.items
            if entry.file in nowhere
        }
        return [
            entry
            for entry in self.ids.file_table
            if (isinstance(entry, Group) and entry.stored)
            or (
                isinstance(entry, StoredFile)
                and _is_stored(entry)
                and id(entry) not in embedded
            )
        ]

    def group_file(self, group: Group, start: int, padding: EndPadding) -> Parts:
        """Record embedded-file locations relative to the FILE body."""
        contents = group_contents(self.archive, group, self.ids, self.serialized, padding)

        data, embedded = grp.write_parts(contents)
        self.place(group, NULL_TYPE, start, len(data))

        # Before 2.3, only embedded sequences get file-table locations.
        locates_all = sar.EMBEDDED_FILE_LOCATIONS.available_in(self.archive.version)
        located = self.layout.embedded_locations
        for entry, location in zip(group.items, embedded, strict=True):
            if location is None or entry.copy is not None:
                continue

            file = entry.file
            if file.kind is FileKind.SEQUENCE or located.get(file, locates_all):
                position, size = location
                self.place(entry.file, ElementType.BYTE_STREAM, start + position, size)

        return data

    def cut_group(self, cut: CutGroup, start: int) -> bytes:
        """Preserve a truncated group, rejecting edits that would lose data."""
        group = cut.group
        files = [file for file, _, _ in cut.files]
        same_files = len(group.items) == len(files) and all(
            entry.file is file and entry.copy is None
            for entry, file in zip(group.items, files, strict=True)
        )

        if not same_files or group.linked or group.loads:
            raise WriteError(f"cannot change {describe(group)}: its data is cut off")

        # Newly attached bytes need another group to store them. This group's
        # bytes are discarded when saving the truncated archive.
        for file in files:
            others = self.users.get(id(file), [])
            if not file.is_empty and not any(map(self.writes_files, others)):
                raise WriteError(
                    f"cannot save {describe(file)} in {describe(group)}: "
                    "its data is cut off and no other group stores it"
                )

        self.place(group, NULL_TYPE, start, cut.size)
        for file, offset, size in cut.files:
            self.place(file, ElementType.BYTE_STREAM, start + offset, size)

        return bytes(cut.size)

    def writes_files(self, group: Group) -> bool:
        written = group.stored or group.external_path is not None
        return written and not group.linked and id(group) not in self.cut_groups

    def place(self, entry: object, type_id: int, offset: int, size: int) -> None:
        location = SizedReference(type_id, offset, size)
        self.locations.setdefault(id(entry), location)

    def file_info(self, entry: SoundFile | WaveArchive | Group) -> FileInfo:
        if isinstance(entry, StoredFile) and entry.external_path is not None:
            return FileInfo(ExternalFileInfo(entry.external_path))

        location = self.locations.get(id(entry))
        if location is None:
            if isinstance(entry, Group):
                points_nowhere = not entry.stored
            else:
                points_nowhere = entry in self.layout.null_locations

            if not points_nowhere:
                return FileInfo()

            location = SizedReference()

        return FileInfo(InternalFileInfo(location, self.file_groups_of(entry)))

    def file_groups_of(self, entry: SoundFile | WaveArchive | Group) -> IdTable:
        archive = self.archive
        lists_groups = sar.FILE_GROUPS.available_in(archive.version)
        if isinstance(entry, Group) or not lists_groups:
            return IdTable()

        users = self.users.get(id(entry), [])
        groups = listed_groups(self.layout, entry, users, archive.groups)
        return IdTable([self.ids.item(group, entry) for group in groups])


def group_contents(
    archive: "SoundArchive",
    group: Group,
    ids: Ids,
    serialized: Serialized,
    end_padding: EndPadding,
) -> grp.Group:
    """Serialize a group using the IDs assigned to its owning archive."""
    items = []
    for entry in group.items:
        stored = None
        if group.linked:
            if entry.copy is not None:
                raise WriteError(f"cannot save {describe(group)}: linked groups cannot hold copies")
        else:
            stored = serialized.data(entry.copy_or_file)

        items.append(grp.GroupItem(ids.file(entry.file, group), stored))

    empty = layout_of(archive).empty_load_id
    loads = [
        GroupItemInfoEx(
            empty if load.item is None else ids.item(load.item, group), load.parts
        )
        for load in group.loads
    ]
    return grp.Group(
        items=items,
        archive_items=loads,
        end_padding=end_padding,
        platform=archive.platform,
        version=archive.target.version(FileKind.GROUP),
    )


def shipped_padding(layout: Layout, group: Group) -> EndPadding:
    return layout.group_file_paddings.get(group, EndPadding.UNSTORED)


def _is_stored(file: StoredFile) -> bool:
    return not file.is_external and not file.is_empty


def files_after_cut(archive: "SoundArchive") -> list[GroupFile]:
    return FileBlock(archive, Ids(archive), layout_of(archive)).files_after_cut()


def _ships(entry: object) -> TypeGuard[Group]:
    return isinstance(entry, Group) and entry.external_path is not None
