"""Expose Alto recordings through editable archive models.

load_audio_collection() reads BWAV files and modern BARS resources. Folders keep external recordings on disk. A
folder inside a game's romfs is layered with the game's updates and add-on content (layers.py). A mod folder can go
on top. Switch and Switch 2 share this format. The platform selects a playback target and does not identify the game.

The loader records each recording's BARS entry in a Collection (resources.py). Editing and mod saving use it.
A mod file that can't be read, or doesn't match the stream file it prefetches, is replaced by the game's copy.
Collection.problems names each one.
"""

import os
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from pysar_core.errors import ArgumentError, FormatError, UnsupportedError
from pysar_core.filesystem import StrPath
from pysar_core.formats import Detected, FileKind, bars, bwav, zstd
from pysar_core.formats.support import Target
from pysar_core.game_audio.alto.layers import Layer, LayeredFiles, LayerKind, find_layers, mod_folder, romfs_of
from pysar_core.game_audio.alto.resources import Collection, Entry, Resource, set_layout, signature
from pysar_core.model.archive import SoundArchive
from pysar_core.model.files import SoundFile
from pysar_core.model.items import Player, StreamSound
from pysar_core.platform import Family, Platform
from pysar_core.versions import Version

BARS_SUFFIXES = (".bars", ".bars.zs")
BWAV_SUFFIX = ".bwav"
PLAYER_NAME = "Recordings"


def load_audio_collection(
    source: StrPath, *, platform: Platform | None = None, mod: StrPath | None = None
) -> SoundArchive:
    """Open a recording file or recursively collect a resource folder.

    BARS prefetch entries resolve their full BWAV beside the resource or in its Stream folder. Unresolved entries stay
    visible but cannot play. External files remain on disk until playback.

    Args:
        platform: Switch or Switch 2. None uses Switch because both consoles share the resource format.
        mod: A mod's root folder, laid out like the game's romfs (layers.mod_folder()). Its files replace the
            game's. None opens the game as it is.

    Raises:
        ArgumentError: If the target platform cannot play Alto resources.
        FormatError: If the source has no supported recordings or a full recording does not match its BARS entry.
    """
    target_platform = Platform.SWITCH if platform is None else platform
    if target_platform not in (Platform.SWITCH, Platform.SWITCH_2):
        raise ArgumentError(f"recordings require a Switch or Switch 2 target, got {target_platform.name!r}")

    path = Path(source)
    folder = path.is_dir()
    root = path if folder else path.parent
    split = romfs_of(root)
    inside = split[1] if split is not None else PurePosixPath(root.name)
    layers = find_layers(root) if folder else [Layer(root, LayerKind.BASE)]
    if mod is not None:
        layers.append(Layer(mod_folder(Path(mod), inside), LayerKind.MOD))
    files = LayeredFiles(layers)

    archive = SoundArchive(Target.newest(target_platform, Family.ALTO))
    archive.path = path
    collection = Collection(root, inside, layers, files, mod=None if mod is None else Path(mod))
    loader = _Loader(archive, collection, prefixed=folder)
    # A single opened file is the only resource. Other files in its folder can still hold its full recordings.
    for relative in files if folder else [path.name]:
        lower = relative.lower()
        if lower.endswith(BARS_SUFFIXES):
            loader.resource(relative)
        elif lower.endswith(BWAV_SUFFIX):
            loader.loose(relative)

    if not archive.sounds:
        raise FormatError(f"collection {str(path)!r} contains no supported BWAV recordings")
    for resource in collection.resources:
        resource.saved = signature(resource)
    set_layout(archive, collection)
    archive.history.mark_saved()
    return archive


class _Mismatch(FormatError):
    """A BARS entry whose full recording doesn't match it."""

    def __init__(self, message: str, stream: str, entry: str) -> None:
        super().__init__(message)
        self.stream = stream
        self.entry = entry


class _Loader:
    """Load resources and streams. A broken mod file falls back to the game's copy and is noted as a problem."""

    def __init__(self, archive: SoundArchive, collection: Collection, *, prefixed: bool) -> None:
        self.archive = archive
        self.collection = collection
        self.prefixed = prefixed
        self.player = Player(PLAYER_NAME)
        archive.players.append(self.player)
        self.streams: dict[str, tuple[SoundFile, bwav.Metadata]] = {}
        # Mod files replaced by the game's copy, by path relative to the root. None leaves the file out.
        self.fallbacks: dict[str, Path | None] = {}
        # Entries played from their prefetch copy because their stream file doesn't match: (resource, entry name)
        self.unresolved: set[tuple[str, str]] = set()

    def resource(self, relative: str) -> None:
        while True:
            path = self._path(relative)
            if path is None:
                return
            try:
                self._commit(self._resource(relative, path))
                return
            except (FormatError, UnsupportedError) as error:
                mismatch = error if isinstance(error, _Mismatch) else None
                if mismatch is not None and self._from_mod(mismatch.stream) and mismatch.stream not in self.streams:
                    self._fall_back(mismatch.stream, error)
                elif self._from_mod(relative):
                    self._fall_back(relative, error)
                elif mismatch is not None and mismatch.stream not in self.fallbacks and self._from_mod(mismatch.stream):
                    # Other entries already play the mod's stream. This one keeps only its prefetch copy.
                    self.collection.problems.append(f"{self._path(mismatch.stream)} doesn't match {relative}: {error}.")
                    self.unresolved.add((relative, mismatch.entry))
                else:
                    raise

    def loose(self, relative: str) -> None:
        while True:
            path = self._path(relative)
            if path is None:
                return
            try:
                file, metadata, new = self._stream(relative, path)
                break
            except (FormatError, UnsupportedError) as error:
                if not self._from_mod(relative):
                    raise
                self._fall_back(relative, error)
        if new:
            self._add_stream(relative, file, metadata)
        name = relative[: -len(BWAV_SUFFIX)] if self.prefixed else PurePosixPath(relative).stem
        self.archive.sounds.append(self._sound(name, file, len(metadata.channels)))

    def _resource(self, relative: str, path: Path) -> "_Staged":
        data = path.read_bytes()
        if zstd.is_zstd(data):
            data = zstd.decompress(data)
        contents = bars.read(data)
        if contents.version != bars.SWITCH_VERSION:
            raise FormatError(f"resource {str(path)!r} is not an Alto BARS resource with BWAV recordings")

        staged = _Staged(Resource(relative, contents))
        prefix = without_suffixes(relative) if self.prefixed else ""
        stored: dict[int, SoundFile] = {}
        for entry in contents.entries:
            if entry.file is None:
                staged.resource.fileless.append(entry)
                continue
            if bytes(entry.file[:4]) != bwav.MAGIC:
                raise FormatError(f"entry {entry.name!r} in BARS resource {str(path)!r} is not a BWAV recording")

            recording = bwav.read(entry.file)
            staged.codecs.add(recording.channels[0].codec)
            full = None
            if is_partial(recording) and (relative, entry.name) not in self.unresolved:
                full = _full_recording(self.collection.files, relative, entry.name)
            found = None if full is None else self._full(full, recording, staged, entry.name)
            prefetch = None
            if found is not None:
                file = found
                prefetch = entry.file
            elif id(entry.file) in stored:
                file = stored[id(entry.file)]
            else:
                original = recording.original
                assert original is not None
                file = SoundFile(original, declared=declared_recording(self.archive, len(original)))
                stored[id(entry.file)] = file
                staged.files.append(file)

            name = f"{prefix}/{entry.name}" if prefix else entry.name
            sound = self._sound(name, file, len(recording.channels))
            staged.sounds.append(sound)
            staged.resource.entries.append(Entry(sound, entry.amta, file, prefetch, file.snapshot()))
        return staged

    def _full(self, relative: str, expected: bwav.Bwav, staged: "_Staged", entry: str) -> SoundFile | None:
        """Return an entry's full recording, None if it's a mod file that was left out."""
        path = self._path(relative)
        if path is None:
            return None
        known = staged.streams.get(relative)
        if known is None:
            file, metadata, new = self._stream(relative, path)
            if new:
                staged.streams[relative] = file, metadata
        else:
            file, metadata = known
        try:
            _check_full_recording(path, metadata, expected)
        except FormatError as error:
            raise _Mismatch(str(error), relative, entry) from error
        return file

    def _stream(self, relative: str, path: Path) -> tuple[SoundFile, bwav.Metadata, bool]:
        """Return a stream's file and header, and whether it's new to the collection."""
        known = self.streams.get(relative)
        if known is not None:
            return *known, False

        with path.open("rb") as source:
            metadata = bwav.read_metadata(source)
            size = source.seek(0, os.SEEK_END)
        declared = declared_recording(self.archive, size)
        directory = self.archive.directory
        assert directory is not None
        try:
            stored = Path(os.path.relpath(path, directory)).as_posix()
            file = SoundFile(external_path=stored, external_size=size, declared=declared)
        except ValueError:
            # Windows has no relative path to another drive. A mod there is read now.
            file = SoundFile(path.read_bytes(), external_path=relative, external_size=size, declared=declared)
        return file, metadata, True

    def _add_stream(self, relative: str, file: SoundFile, metadata: bwav.Metadata) -> None:
        self.archive.files.append(file)
        self.collection.codecs.add(metadata.channels[0].codec)
        self.collection.streams[file] = relative
        self.collection.saved_streams[file] = file.snapshot()
        self.streams[relative] = file, metadata

    def _commit(self, staged: "_Staged") -> None:
        for relative, (file, metadata) in staged.streams.items():
            self._add_stream(relative, file, metadata)
        self.archive.files.extend(staged.files)
        self.archive.sounds.extend(staged.sounds)
        self.collection.codecs |= staged.codecs
        self.collection.resources.append(staged.resource)

    def _path(self, relative: str) -> Path | None:
        if relative in self.fallbacks:
            return self.fallbacks[relative]
        return self.collection.files.path(relative)

    def _from_mod(self, relative: str) -> bool:
        if relative in self.fallbacks:
            return False
        layer = self.collection.files.layer(relative)
        return layer is not None and layer.kind is LayerKind.MOD

    def _fall_back(self, relative: str, error: Exception) -> None:
        game = self.collection.files.below(relative, LayerKind.MOD)
        mod = self.collection.files.path(relative)
        outcome = "The game's copy is used instead" if game is not None else "It's left out"
        self.collection.problems.append(f"{mod} can't be used: {error}. {outcome}.")
        self.fallbacks[relative] = game

    def _sound(self, name: str, file: SoundFile, channels: int) -> StreamSound:
        return StreamSound(
            name=name,
            file=file,
            player=self.player,
            channel_count=channels,
            track_flags=(1 << ((channels + 1) // 2)) - 1,
            user_params=[],
            sound_3d=None,
        )


@dataclass(eq=False, slots=True)
class _Staged:
    """A resource read but not yet added, so a failed read leaves the collection as it was."""

    resource: Resource
    sounds: list[StreamSound] = field(default_factory=list)
    files: list[SoundFile] = field(default_factory=list)
    streams: dict[str, tuple[SoundFile, bwav.Metadata]] = field(default_factory=dict)
    codecs: set[int] = field(default_factory=set)


def is_partial(recording: bwav.Bwav | bwav.Metadata) -> bool:
    """Whether a recording holds only the start of its samples, like a BARS prefetch copy."""
    return recording.prefetch or any(
        channel.sample_count < channel.original_sample_count for channel in recording.channels
    )


def full_recording_paths(relative: str, name: str) -> tuple[str, ...]:
    """List where a BARS entry's full recording may be, relative to the collection root."""
    # Asset names must not escape the folders used for full-recording lookup.
    if not name or PurePosixPath(name).name != name or name in (".", "..") or "\\" in name:
        raise FormatError(f"recording name {name!r} in BARS resource {relative!r} must be a single asset name")
    folder, _, file_name = relative.rpartition("/")
    folder = f"{folder}/" if folder else ""
    file = f"{name}{BWAV_SUFFIX}"
    return f"{folder}Stream/{file}", f"{folder}{without_suffixes(file_name)}_Stream/{file}", f"{folder}{file}"


def without_suffixes(relative: str) -> str:
    """Drop a resource path's .bars and .zs suffixes in any case."""
    for suffix in (".zs", ".bars"):
        if relative.lower().endswith(suffix):
            relative = relative[: -len(suffix)]
    return relative


def declared_recording(archive: SoundArchive, size: int) -> Detected:
    return Detected("BWAV", FileKind.STREAM, Family.ALTO, archive.platform, Version(1, 0).of(Family.ALTO), size)


def _full_recording(files: LayeredFiles, relative: str, name: str) -> str | None:
    return next((path for path in full_recording_paths(relative, name) if path in files), None)


def _check_full_recording(path: Path, metadata: bwav.Metadata, expected: bwav.Bwav) -> None:
    if len(metadata.channels) != len(expected.channels) or metadata.checksum != expected.checksum:
        raise FormatError(f"recording {str(path)!r} does not match the BARS recording")
    if is_partial(metadata) or any(
        (channel.sample_rate, channel.original_sample_count) != (prefix.sample_rate, prefix.original_sample_count)
        for channel, prefix in zip(metadata.channels, expected.channels, strict=True)
    ):
        raise FormatError(f"recording {str(path)!r} is not the full BARS recording")
