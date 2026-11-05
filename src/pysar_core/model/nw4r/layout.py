"""Keep the loaded Wii archive layout available for later saves.

The weak source registry stores original file spans and snapshots without extending an archive's lifetime.
Saving uses this state to retain unchanged bytes and older stream channel masks.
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
    # Each stored entry retains its primary file and optional override with the selected wave data.
    items: list[tuple[GroupFile, GroupFile | None, WaveArchive | None]]


# Retain the sound identity with its loaded channel count and original bitmask.
ChannelMasks = dict[int, tuple[StreamSound, int, int]]


@dataclass(slots=True)
class Source:
    """Original layout and file snapshots retained for save-time comparisons.

    hidden is None when the loaded implicit group cannot be reproduced by the model.
    """

    rsar: Rsar
    groups: list[LoadedGroup]
    hidden: list[tuple[SoundFile, WaveArchive | None]] | None
    item_lists: list[list[object]]
    snapshots: dict[int, tuple[StoredFile, object]] = field(default_factory=dict)
    channel_masks: ChannelMasks = field(default_factory=dict)


sources: "weakref.WeakKeyDictionary[SoundArchive, Source]" = weakref.WeakKeyDictionary()


def hidden_group(archive: "SoundArchive") -> list[SoundFile]:
    grouped = {id(entry.file) for entry in archive.group_items() if entry.copy is None}
    return [file for file in archive.files if not file.is_external and not file.is_empty and id(file) not in grouped]
