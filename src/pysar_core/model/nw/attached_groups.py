"""Attach external NintendoWare groups to an opened archive.

Group matching uses names and recorded file memberships. Truncated archives also require matching file offsets.
Attachment supplies missing bytes without creating history edits.
"""

from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from pysar_core.binary import Buffer, view_of
from pysar_core.errors import UnsupportedError
from pysar_core.formats.nw import grp
from pysar_core.formats.nw.grp import LoadFlag
from pysar_core.model.files import Serialized, StoredFile
from pysar_core.model.items import Group, GroupFile, GroupItem, GroupLoad
from pysar_core.model.nw.common import EMPTY_LOAD_IDS, Ids, file_table, group_is_linked, groups_using_files, loaded_item
from pysar_core.model.nw.file_block import group_contents, shipped_padding
from pysar_core.model.nw.layout import CutGroup, Layout, layout_of

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


def unattached_groups(archive: "SoundArchive") -> list[Group]:
    """Return groups whose embedded data still needs an external file."""
    cut = {id(cut.group) for cut in layout_of(archive).cut_groups}
    return [
        group
        for group in archive.groups
        if group.external_path is None and (id(group) in cut or not (group.stored or group.items or group.loads))
    ]


def files_cut_off(archive: "SoundArchive") -> list[StoredFile]:
    """Return resources whose recorded bytes extend beyond the main archive."""
    cut_groups = layout_of(archive).cut_groups
    return [file for cut in cut_groups for file, _, _ in cut.files]


def files_in_group_file(archive: "SoundArchive", data: Buffer) -> list[tuple[StoredFile, bytes | memoryview]]:
    """Match embedded file bytes to resources using the current save order."""
    table = file_table(archive)
    found: list[tuple[StoredFile, bytes | memoryview]] = []
    for item in grp.read(data).items:
        entry = _table_entry(table, item.file_id)
        if item.file is not None and isinstance(entry, StoredFile):
            found.append((entry, item.file))

    return found


def group_of_group_file(archive: "SoundArchive", data: Buffer) -> Group | None:
    """Find a group through file memberships when its filename is unknown.

    Returns:
        The unique matching group or None when the recorded memberships are absent or ambiguous.
    """
    return _group_named_by(archive, grp.read(data), file_table(archive))


def _group_named_by(archive: "SoundArchive", contents: grp.Group, table: list[GroupFile | Group]) -> Group | None:
    file_groups = layout_of(archive).file_groups
    common: set[int] | None = None
    for item in contents.items:
        entry = _table_entry(table, item.file_id)
        listed = file_groups.get(entry) if isinstance(entry, StoredFile) else None
        if listed is None:
            return None

        ids = {id(group) for group in listed.listed}
        common = ids if common is None else common & ids

    found = [group for group in archive.groups if common and id(group) in common]
    return found[0] if len(found) == 1 else None


def group_file_data(archive: "SoundArchive", group: Group) -> bytes:
    """Serialize a group with file IDs from the current archive order."""
    padding = shipped_padding(layout_of(archive), group)
    contents = group_contents(archive, group, Ids(archive), Serialized(), padding)
    return grp.write(contents)


def attach_group_file(archive: "SoundArchive", data: Buffer, path: str) -> Group | None:
    """Attach matching group bytes without recording a history edit.

    Empty resources receive the supplied data. Distinct copies remain attached to their group.

    Args:
        path: Path relative to the archive folder.

    Returns:
        The attached group or None when names and recorded layout cannot identify a match.
    """
    data = view_of(data).cast("B")
    table = file_table(archive)
    contents = grp.read(data)
    named = {group.name: group for group in archive.groups}
    stem = PurePosixPath(path).stem
    group = named.get(stem) or _group_named_by(archive, contents, table)
    if group is None or not any(group is each for each in unattached_groups(archive)):
        return None

    layout = layout_of(archive)
    cut = next((cut for cut in layout.cut_groups if cut.group is group), None)
    files = _files_named(contents, table)
    if files is None or (cut is not None and not _is_where_cut_off(cut, data, files)):
        return None

    loaded = _loads_of(archive, contents)
    empty_load_id = _empty_load_id(archive, group, contents)
    linked = group_is_linked(contents)

    group.items = _held_items(contents, files)
    group.loads = loaded
    group.linked = linked
    group.external_path = path
    if empty_load_id is not None:
        layout.empty_load_id = empty_load_id

    layout.group_file_paddings[group] = contents.end_padding
    if cut is not None:
        layout.cut_groups.remove(cut)

    _record_group_users(archive, layout)
    return group


def _table_entry(table: list[GroupFile | Group], file_id: int) -> GroupFile | Group | None:
    return table[file_id] if 0 <= file_id < len(table) else None


def _files_named(contents: grp.Group, table: list[GroupFile | Group]) -> list[GroupFile] | None:
    files: list[GroupFile] = []
    for item in contents.items:
        entry = _table_entry(table, item.file_id)
        if not isinstance(entry, StoredFile):
            return None

        files.append(entry)

    return files


def _loads_of(archive: "SoundArchive", contents: grp.Group) -> list[GroupLoad]:
    loaded = []
    for load in contents.archive_items:
        item = None
        if load.item_id not in EMPTY_LOAD_IDS:
            item = loaded_item(archive, load.item_id)

        loaded.append(GroupLoad(item, LoadFlag(load.load_flag)))

    return loaded


def _empty_load_id(archive: "SoundArchive", group: Group, contents: grp.Group) -> int | None:
    ids = {load.item_id for load in contents.archive_items}
    ids &= set(EMPTY_LOAD_IDS)
    others = [each for each in archive.groups if each is not group]
    other_loads = [load for each in others for load in each.loads]
    others_empty = any(load.item is None for load in other_loads)
    if len(ids) > 1 or (others_empty and ids - {layout_of(archive).empty_load_id}):
        raise UnsupportedError(
            f"group {group.name!r} uses empty load IDs {sorted(ids)!r}, "
            f"inconsistent with archive ID {layout_of(archive).empty_load_id!r}"
        )

    return ids.pop() if ids else None


def _held_items(contents: grp.Group, files: list[GroupFile]) -> list[GroupItem]:
    items = []
    for item, entry in zip(contents.items, files, strict=True):
        if item.file is not None and entry.is_empty:
            entry.hold_data(item.file)

        copy = None
        if item.file is not None and not entry.has_data(item.file):
            copy = type(entry)(item.file)

        items.append(GroupItem(entry, copy))

    return items


def _is_where_cut_off(cut: CutGroup, data: Buffer, files: list[GroupFile]) -> bool:
    if len(data) != cut.size:
        return False

    embedded = zip(files, grp.embedded_files(data), strict=True)
    found = {(id(file), location) for file, location in embedded}
    return all((id(file), (offset, size)) in found for file, offset, size in cut.files)


def _record_group_users(archive: "SoundArchive", layout: Layout) -> None:
    users = groups_using_files(archive)
    for file, groups in layout.file_groups.items():
        groups.users = users.get(id(file), [])
