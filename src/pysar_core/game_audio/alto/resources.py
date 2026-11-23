"""Keep the BARS resources and stream files behind an Alto collection's recordings.

An opened collection lists one stream sound per BARS entry and per loose BWAV. Collection keeps what saving needs and
the model doesn't hold: which BARS each entry lives in, its AMTA record, and its prefetch copy when the full
recording streams from a BWAV of its own. Sounds that name the same full recording share one SoundFile.

Entries and their AMTA records change through archive history, so undo and redo keep them in step with the sounds.
layout_of() finds an archive's collection. The weak keys let it expire with the archive.
"""

import weakref
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from pysar_core.formats.bars import Bars, BarsEntry
from pysar_core.game_audio.alto.layers import Layer, LayeredFiles, LayerKind, romfs_of
from pysar_core.model.files import SoundFile
from pysar_core.model.items import StreamSound

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

ZSTD_SUFFIX = ".zs"


@dataclass(eq=False, slots=True)
class Entry:
    """A BARS entry and the recording it plays.

    Attributes:
        file: The full recording. The BARS stores it unless prefetch is set.
        prefetch: The stored prefetch copy of file as opened. None when the BARS stores the full recording.
        opened: file's snapshot token when the entry was read. Another token means the recording changed since.
    """

    sound: StreamSound
    amta: bytes | memoryview
    file: SoundFile
    prefetch: bytes | memoryview | None = None
    opened: object = None

    @property
    def name(self) -> str:
        """The entry's asset name, the last part of its sound's name."""
        return (self.sound.name or "").rsplit("/", 1)[-1]


@dataclass(eq=False, slots=True)
class Resource:
    """A BARS file and its entries in stored order.

    Attributes:
        path: Path relative to the collection root, with forward slashes and its .zs suffix if compressed.
        bars: The BARS as opened. Its header fields and name-hash table are written back unchanged.
        fileless: Entries without audio, written back as they are.
        saved: What the entries were when opened or last saved. Saving skips a resource whose entries still match.
    """

    path: str
    bars: Bars
    entries: list[Entry] = field(default_factory=list)
    fileless: list[BarsEntry] = field(default_factory=list)
    saved: tuple[object, ...] = ()

    @property
    def compressed(self) -> bool:
        return self.path.lower().endswith(ZSTD_SUFFIX)


@dataclass(eq=False, slots=True)
class Collection:
    """Where an Alto collection's files come from and what saving last wrote.

    Attributes:
        root: The folder resource and stream paths are relative to. For a single opened file, its folder.
        inside: root's path inside the game's romfs. Mods mirror it.
        layers: The folders merged into root's place, oldest first. A mod's folder comes last.
        streams: Path relative to root of each full recording stored in a BWAV of its own.
        saved_streams: Each stream file's snapshot token when opened or last saved.
        codecs: The BWAV codecs the collection's recordings use.
        problems: Mod files the collection couldn't use, as sentences naming the file.
    """

    root: Path
    inside: PurePosixPath
    layers: list[Layer]
    files: LayeredFiles
    resources: list[Resource] = field(default_factory=list)
    streams: dict[SoundFile, str] = field(default_factory=dict)
    saved_streams: dict[SoundFile, object] = field(default_factory=dict)
    codecs: set[int] = field(default_factory=set)
    problems: list[str] = field(default_factory=list)
    mod: Path | None = None

    def entries_of(self, file: SoundFile) -> list[tuple[Resource, Entry]]:
        """List every BARS entry that stores or prefetches a recording."""
        return [(resource, entry) for resource in self.resources for entry in resource.entries if entry.file is file]

    def entry_of(self, sound: StreamSound) -> tuple[Resource, Entry] | None:
        """Find a sound's BARS entry. None for a loose BWAV."""
        for resource in self.resources:
            for entry in resource.entries:
                if entry.sound is sound:
                    return resource, entry
        return None

    def romfs_folders(self) -> list[tuple[Path, LayerKind]]:
        """List the romfs folder of each layer, oldest first. Empty for a collection outside a game's romfs."""
        if romfs_of(self.root) is None:
            return []
        return [(romfs_folder(layer.folder, self.inside), layer.kind) for layer in self.layers]

    def game_file(self, inside: PurePosixPath) -> Path | None:
        """Find the newest copy of a file inside the romfs in the game's own layers, not a mod's or add-on content's.

        Files outside the opened folder are found too, like a table the game reads beside it.
        """
        for folder, kind in reversed(self.romfs_folders()):
            path = folder.joinpath(*inside.parts)
            if kind not in (LayerKind.MOD, LayerKind.ADD_ON) and path.is_file():
                return path
        return None


def romfs_folder(folder: Path, inside: PurePosixPath) -> Path:
    """Return the romfs folder that holds folder, whose path inside it is inside."""
    return folder.parents[len(inside.parts) - 1] if inside.parts else folder


_layouts: "weakref.WeakKeyDictionary[SoundArchive, Collection]" = weakref.WeakKeyDictionary()


def layout_of(archive: "SoundArchive") -> Collection | None:
    return _layouts.get(archive)


def set_layout(archive: "SoundArchive", collection: Collection) -> None:
    _layouts[archive] = collection


def signature(resource: Resource) -> tuple[object, ...]:
    """Identify a resource's current entries for comparison with Resource.saved.

    Edits replace values instead of mutating them, so identities tell what changed. A parsed file may have been edited
    in place and never matches.
    """
    parts: list[object] = []
    for entry in resource.entries:
        file = entry.file
        parts += [
            entry,
            entry.sound.name,
            entry.amta,
            entry.opened,
            file.snapshot(),
            object() if file.is_loaded else None,
        ]
    return tuple(parts)


def same(left: tuple[object, ...], right: tuple[object, ...]) -> bool:
    if len(left) != len(right):
        return False
    return all(a is b or (isinstance(a, str) and a == b) for a, b in zip(left, right, strict=True))
