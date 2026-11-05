"""Retain the source layout of a loaded Wii archive.

Loading records a Source so saving can reuse unchanged FILE data and channel
masks. The weak registry keeps this format-specific state out of the shared
archive model. hidden_group() derives the final group required by the game.
"""

import weakref
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from pysar_core.formats.nw4r.rsar import Rsar
from pysar_core.model.files import SoundFile, StoredFile, WaveArchive
from pysar_core.model.items import Group, GroupFile, StreamSound

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


@dataclass(slots=True)
class LoadedGroup:
    group: Group
    # The file, its group copy and the wave archive stored for each item.
    items: list[tuple[GroupFile, GroupFile | None, WaveArchive | None]]


ChannelMasks = dict[int, tuple[StreamSound, int, int]]


@dataclass(slots=True)
class Source:
    """Loaded layout and file snapshots used to recognize unchanged data."""

    rsar: Rsar
    groups: list[LoadedGroup]
    # None disables layout reuse when the hidden group was not canonical.
    hidden: list[tuple[SoundFile, WaveArchive | None]] | None
    item_lists: list[list[object]]
    snapshots: dict[int, tuple[StoredFile, object]] = field(default_factory=dict)
    # Pre-1.4 masks can select noncontiguous channels. Retain both the loaded
    # count and mask so saving an unchanged count preserves that selection.
    channel_masks: ChannelMasks = field(default_factory=dict)


sources: "weakref.WeakKeyDictionary[SoundArchive, Source]" = weakref.WeakKeyDictionary()


def hidden_group(archive: "SoundArchive") -> list[SoundFile]:
    grouped = {id(entry.file) for entry in archive.group_items() if entry.copy is None}
    return [
        file
        for file in archive.files
        if not file.is_external and not file.is_empty and id(file) not in grouped
    ]
