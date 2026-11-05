"""Retain JAudio2 loading details needed for faithful saves.

Layouts associate editable model objects with BAA commands and original bytes. The weak archive keys let this state
expire with its owning archive.
"""

import weakref
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from pysar_core.formats.jaudio import bsft, bst
from pysar_core.formats.jaudio.baa import BaaCommand
from pysar_core.formats.rarc import Rarc, RarcFile
from pysar_core.model.files import SoundFile, StoredFile, WaveArchive
from pysar_core.model.items import Bank, Player, Sound, SoundSet
from pysar_core.model.jaudio_game.profiles import UNKNOWN, GameProfile
from pysar_core.platform import Family

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

# Paths are game conventions rather than BAA fields. Discovery tries these before scanning other files.
SEQUENCE_ARCHIVE = "Seqs/JaiSeq.arc"
WAVE_FOLDER = "Waves"


@dataclass(slots=True)
class Section:
    """Keep a table section and its original group identities."""

    name: str
    sets: list[SoundSet] = field(default_factory=list)
    effects: bool = False


@dataclass(slots=True)
class Root:
    """Keep the on-disk root bytes and their decompressed BAA."""

    data: bytes
    baa: bytes


@dataclass(slots=True)
class SequenceArchive:
    """Keep the current RARC and the original bytes needed for undo and Save As."""

    data: bytes
    compressed: bool
    rarc: Rarc
    # This baseline stays fixed across saves into different destinations.
    opened_data: bytes
    files: list[tuple[RarcFile, SoundFile, object]] = field(default_factory=list)
    # Snapshot objects stay alive beside their IDs to prevent ID reuse. Values keep compressed member bytes.
    originals: dict[int, tuple[object, bytes]] = field(default_factory=dict)


@dataclass(slots=True)
class Layout:
    """Retain binary layout details that the editable model does not represent."""

    compressed: bool = False
    commands: list[tuple[BaaCommand, StoredFile | None]] = field(default_factory=list)
    collections: dict[int, list[list[tuple[BaaCommand, StoredFile | None]]]] = field(default_factory=dict)
    command_banks: dict[int, Bank] = field(default_factory=dict)
    static_sequences: dict[int, StoredFile] = field(default_factory=dict)
    stream_table: bsft.Bsft | None = None
    filled_groups: dict[StoredFile, tuple[int, ...]] = field(default_factory=dict)
    sections: list[Section] = field(default_factory=list)
    # Effects have one category per group. Other groups share their section category.
    categories: dict[SoundSet, Player] = field(default_factory=dict)
    records: dict[Sound, bst.Sound] = field(default_factory=dict)
    # Preserve the opaque bytes addressed by each BST group header.
    group_data: dict[SoundSet, bytes] = field(default_factory=dict)
    # Pairs hold the unique model name followed by the possibly duplicated BSTN name.
    group_names: dict[SoundSet, tuple[str, str]] = field(default_factory=dict)
    sequence_ids: dict[SoundFile, int] = field(default_factory=dict)
    stream_paths: dict[SoundFile, str] = field(default_factory=dict)
    # Companion discovery can relocate files without changing their WSYS group names.
    wave_names: dict[WaveArchive, str] = field(default_factory=dict)
    game: GameProfile = UNKNOWN[Family.JAUDIO2]
    sequence_archive: str = SEQUENCE_ARCHIVE
    root: Root | None = None
    sequences: SequenceArchive | None = None
    tables_checked: bool = False
    # Never advance this baseline on save. Each new destination needs every edit since opening.
    opened_snapshots: dict[StoredFile, object] = field(default_factory=dict)
    # Keys are snapshot IDs for sequences or id(self) for the root BAA cache.
    compressed_data: dict[int, tuple[object, bytes]] = field(default_factory=dict)
    loaded_baa: int | None = None
    loaded_sizes: dict[StoredFile, int] = field(default_factory=dict)
    # These FILE marks refer to unreferenced RARC members attached after the root files.
    pending_file_marks: set[int] = field(default_factory=set)

    def all_commands(self) -> list[tuple[BaaCommand, StoredFile | None]]:
        """Return commands in load order including nested BAA collections."""
        found = []
        pending = [iter(self.commands)]
        while pending:
            entry = next(pending[-1], None)
            if entry is None:
                pending.pop()
                continue

            command, file = entry
            found.append((command, file))
            children = self.collections.get(id(command), ())
            pending.append(iter([entry for commands in children for entry in commands]))

        return found

    def sequence_file(self, file_id: int) -> SoundFile | None:
        found = (file for file, each in self.sequence_ids.items() if each == file_id)
        return next(found, None)


_layouts: "weakref.WeakKeyDictionary[SoundArchive, Layout]" = weakref.WeakKeyDictionary()


def layout_of(archive: "SoundArchive") -> Layout | None:
    return _layouts.get(archive)


def record_layout(archive: "SoundArchive", layout: Layout) -> None:
    _layouts[archive] = layout
