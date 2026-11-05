"""Preserve game-specific NintendoWare archive layouts during editing.

Loading records differences from the version's usual layout here, and saving
reuses them while the affected objects remain. Records live in a weak
mapping so archives created from scratch use defaults and discarded archives
release their layout metadata.
"""

import weakref
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from pysar_core.formats.nw.common import INVALID_ID
from pysar_core.formats.nw.grp import EndPadding
from pysar_core.model.files import StoredFile
from pysar_core.model.items import Group, GroupFile

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


@dataclass(slots=True)
class CutGroup:
    """A truncated group with known file positions and unknown loads."""

    group: Group
    size: int
    # Offsets are relative to the group file, and sizes are in bytes.
    files: list[tuple[GroupFile, int, int]]


@dataclass(slots=True)
class FileGroups:
    """Preserve the unused per-file group lists written by different SDK tools.

    Mario Kart 8 lists each group once, New Super Mario Bros. U repeats
    groups per entry, and Splatoon omits wave-archive users. Keep the loaded
    list until its group membership changes.
    """

    listed: list[Group]
    # Membership at load time, including linked groups.
    users: list[Group]


@dataclass(slots=True)
class Layout:
    """Overrides of the version defaults, tied to the loaded model objects."""

    cut_groups: list[CutGroup] = field(default_factory=list)
    embedded_locations: dict[GroupFile, bool] = field(default_factory=dict)
    null_locations: set[StoredFile] = field(default_factory=set)
    empty_load_id: int = INVALID_ID
    prefetch_room: bool = False
    unread_buffer_times: int | None = None
    file_groups: dict[StoredFile, FileGroups] = field(default_factory=dict)
    group_file_paddings: dict[Group, EndPadding] = field(default_factory=dict)
    stream_files_last: bool | None = None


_layouts: "weakref.WeakKeyDictionary[SoundArchive, Layout]" = (
    weakref.WeakKeyDictionary()
)


def layout_of(archive: "SoundArchive") -> Layout:
    """Return a fresh default layout for an archive without a loaded record."""
    layout = _layouts.get(archive)
    return Layout() if layout is None else layout


def record_layout(archive: "SoundArchive", layout: Layout) -> None:
    _layouts[archive] = layout


def listed_groups(layout: Layout, file: StoredFile, users: list[Group], groups: list[Group]) -> list[Group]:
    loaded = layout.file_groups.get(file)
    if loaded is None or loaded.users != users:
        return users

    present = {id(group) for group in groups}
    return [group for group in loaded.listed if id(group) in present]
