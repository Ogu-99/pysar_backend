"""Retain JAudio1 metadata that the editable model does not represent.

Loaded AAF sections supply record templates and preserve section order. Companion snapshots support selective saves
and memory warnings. Records live in a weak mapping keyed by archive identity.
"""

import weakref
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from pysar_core.formats.jaudio import aaf, barc, sound_names, sound_table, stream_list
from pysar_core.model.files import SoundFile, StoredFile
from pysar_core.model.items import Sound, SoundSet
from pysar_core.model.jaudio_game.profiles import UNKNOWN, GameProfile
from pysar_core.platform import Family

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

# Luigi's Mansion uses these companion folders. The Wind Waker uses a RARC for sequences.
WAVE_FOLDER = "Banks"
SEQUENCE_FOLDER = "Seqs"
STREAM_FOLDER = "Stream"
SEQUENCE_RARC = "Seqs/JaiSeqs.arc"


@dataclass(frozen=True, slots=True)
class SoundId:
    """Retain a sound record with its original game ID and category position."""

    value: int
    # Categories 16 and 17 hold music sequences and streams respectively.
    category: int
    index: int
    record: sound_table.SoundInfo


@dataclass(slots=True)
class Layout:
    """Retain loaded sections and object identities for reconstruction."""

    init_data: aaf.Aaf
    table: sound_table.SoundTable
    sequence_index: barc.Barc | None = None
    streams: stream_list.StreamList | None = None
    sounds: dict[Sound, SoundId] = field(default_factory=dict)
    loaded_names: dict[int, str] = field(default_factory=dict)
    # Keys are non-alias BARC indices or RARC file IDs when no BARC exists.
    sequence_files: dict[int, SoundFile] = field(default_factory=dict)
    game: GameProfile = UNKNOWN[Family.JAUDIO1]
    # Default paths come from the BARC or game profile. Companion discovery records the actual path.
    sequence_archive: str | None = None
    categories: dict[int, tuple[SoundSet, int]] = field(default_factory=dict)
    # Preserve section entry order and original data generations.
    bank_files: list[tuple[SoundFile, object]] = field(default_factory=list)
    system_files: list[tuple[SoundFile, object]] = field(default_factory=list)
    stream_files: list[SoundFile] = field(default_factory=list)
    # New sounds inherit record fields that the editable model does not expose.
    templates: dict[int, tuple[Sound, sound_table.SoundInfo]] = field(default_factory=dict)
    # None means the archive was loaded from bytes without a companion folder.
    on_disk: "OnDisk | None" = None
    opened_size: int = 0
    engine: SoundFile | None = None
    # Pikmin 2 stores these optional names in PSound.asn beside the AAF.
    names: sound_names.SoundNames | None = None
    names_path: str | None = None

    def id_of(self, sound: Sound) -> SoundId | None:
        return self.sounds.get(sound)


@dataclass(slots=True)
class OnDisk:
    """Retain source-folder data even after an overlay becomes the archive path."""

    # Unchanged companions remain here when saving an overlay elsewhere.
    folder: Path
    opened: dict[int, tuple[StoredFile, object]] = field(default_factory=dict)
    opened_sequences: bytes | memoryview | None = None
    # SHA-256 digests for files first loaded after opening. None means the source file did not exist.
    originals: dict[int, tuple[StoredFile, str | None]] = field(default_factory=dict)
    # Original byte sizes supply growth warnings without assuming game allocation budgets.
    sizes: dict[int, int] = field(default_factory=dict)


_layouts: "weakref.WeakKeyDictionary[SoundArchive, Layout]" = weakref.WeakKeyDictionary()


def layout_of(archive: "SoundArchive") -> Layout | None:
    return _layouts.get(archive)


def record_layout(archive: "SoundArchive", layout: Layout) -> None:
    _layouts[archive] = layout
