"""Retain NintendoWare layout details that version numbers cannot describe.

Loading associates layout records with model identities. Saving reuses those records while the relevant objects remain.
Weak references release records when their archives are discarded.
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
    """Record recoverable locations inside a truncated group.

    Attributes:
        files: Resource identities with byte offsets and sizes. Offsets start at the group header.
    """

    group: Group
    size: int

    files: list[tuple[GroupFile, int, int]]


@dataclass(slots=True)
class FileGroups:
    """Preserve SDK-specific file membership tables until actual membership changes.

    Mario Kart 8 lists distinct groups. New Super Mario Bros. U repeats groups per entry. Splatoon omits wave archive
    memberships. The original list is retained while its groups remain unchanged.

    Attributes:
        users: Actual memberships at load time. Linked groups are included.
    """

    listed: list[Group]

    users: list[Group]


@dataclass(slots=True)
class Layout:
    """Keep deviations from version defaults associated with the loaded resource identities."""

    cut_groups: list[CutGroup] = field(default_factory=list)
    embedded_locations: dict[GroupFile, bool] = field(default_factory=dict)
    null_locations: set[StoredFile] = field(default_factory=set)
    empty_load_id: int = INVALID_ID
    prefetch_room: bool = False
    unread_buffer_times: int | None = None
    # The player info byte that tells Switch games to load wave archives as advanced wave sounds
    advanced_wave_sounds: int = 0
    file_groups: dict[StoredFile, FileGroups] = field(default_factory=dict)
    group_file_paddings: dict[Group, EndPadding] = field(default_factory=dict)
    stream_files_last: bool | None = None
    # Stored counts of individually loaded wave archives that opened without data, such as external ones.
    wave_counts: dict[StoredFile, int] = field(default_factory=dict)


_layouts: "weakref.WeakKeyDictionary[SoundArchive, Layout]" = weakref.WeakKeyDictionary()


def layout_of(archive: "SoundArchive") -> Layout:
    """Return the loaded record or a fresh default record when none was retained."""
    layout = _layouts.get(archive)
    return Layout() if layout is None else layout


def record_layout(archive: "SoundArchive", layout: Layout) -> None:
    _layouts[archive] = layout


def listed_groups(layout: Layout, file: StoredFile, users: list[Group], groups: list[Group]) -> list[Group]:
    """Reuse the original membership list until the actual group users change."""
    loaded = layout.file_groups.get(file)
    if loaded is None or loaded.users != users:
        return users

    present = {id(group) for group in groups}
    return [group for group in loaded.listed if id(group) in present]
