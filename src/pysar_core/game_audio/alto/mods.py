"""Save an Alto collection's changes as a mod folder.

Game dumps are read-only, so a collection saves only the files it changed. They go into a mod folder laid out like
the game's romfs (layers.mod_folder()). Emulators and Atmosphère load that layout. BARS resources are compressed
again when the game's copy is.

save_mod() compares each changed resource and stream file with the game's own copy. A file equal to the game's isn't
written, and its copy is removed from the collection's own mod folder. Saving again into the same folder skips files
that didn't change since the last save. A file another tool left in the folder is only replaced, never removed.

The game also reads two tables about these files, which saving keeps in step when the collection is inside a romfs.
Super Mario Bros. Wonder describes each voice line in a voice table (voice_tables.py). Mario Kart World lists its
BARS resources larger than 128 KiB in its resource list (resource_lists.py). Both get the same treatment as the files.

Saving never writes into the game's folders.
"""

from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from pysar_core.errors import EditError, WriteError
from pysar_core.filesystem import StrPath, save_file
from pysar_core.formats import amta, bars, bwav, zstd
from pysar_core.game_audio.alto import resource_lists, voice_tables
from pysar_core.game_audio.alto.layers import Layer, LayerKind, mod_folder
from pysar_core.game_audio.alto.resources import Collection, Resource, layout_of, romfs_folder, same, signature
from pysar_core.model.archive import SoundArchive
from pysar_core.model.files import Serialized, SoundFile


@dataclass(frozen=True, slots=True)
class Saved:
    """What save_mod() did.

    Attributes:
        written: Files written, by path relative to the opened folder.
        removed: Files removed from the collection's own mod folder because they equal the game's, named like the
            written files and tables.
        tables: Voice tables and resource lists written, by path inside the romfs. They're outside the opened folder.
    """

    written: list[str]
    removed: list[str]
    tables: list[str] = field(default_factory=list)


def save_mod(archive: SoundArchive, root: StrPath | None = None) -> Saved:
    """Write the collection's changed files into a mod folder and mark the archive saved.

    Args:
        root: The mod's root folder. None uses the folder of the last save or the mod it was opened with.

    Raises:
        EditError: If an edit is active, no folder is known, or root is inside the game's folders.
        WriteError: If a setting can't be stored or a file can't be written.
    """
    if archive.history.editing:
        raise EditError("cannot save during an active archive edit")
    collection = layout_of(archive)
    if collection is None:
        raise EditError("archive isn't an Alto collection opened from disk")
    folder = Path(root) if root is not None else collection.mod
    if folder is None:
        raise EditError("collection has no mod folder yet. Pass the folder to save into")
    archive.check_storable()

    target = mod_folder(folder, collection.inside)
    _check_outside_game(collection.layers, target)
    own = collection.mod is not None and folder.resolve() == collection.mod.resolve()
    writer = _Writer(collection, target, own)

    streams = {file: file.snapshot() for file in collection.streams}
    for file, relative in collection.streams.items():
        if writer.changed(relative, streams[file] is collection.saved_streams.get(file) and not file.is_loaded):
            writer.put(relative, stream_data(collection, file, relative, writer.serialized))

    resources = {id(resource): signature(resource) for resource in collection.resources}
    large: list[str] = []
    for resource in collection.resources:
        if writer.changed(resource.path, same(resources[id(resource)], resource.saved)):
            data = resource_data(resource, writer.serialized)
            writer.put(resource.path, data, compressed=resource.compressed)
            if len(data) > resource_lists.LARGE_SIZE:
                large.append(resource.path)

    if collection.romfs_folders():
        _save_voice_tables(collection, writer)
        _save_resource_list(collection, writer, large)

    collection.saved_streams = streams
    for resource in collection.resources:
        resource.saved = resources[id(resource)]
    if not own:
        collection.mod = folder
        collection.layers = [
            *(layer for layer in collection.layers if layer.kind is not LayerKind.MOD),
            Layer(target, LayerKind.MOD),
        ]
    archive.history.mark_saved()
    return Saved(writer.written, writer.removed, writer.tables)


class _Writer:
    def __init__(self, collection: Collection, target: Path, own: bool) -> None:
        self.collection = collection
        self.target = target
        # Saving into the folder of the last save can skip files that didn't change since
        self.own = own
        self.serialized = Serialized()
        self.written: list[str] = []
        self.removed: list[str] = []
        self.tables: list[str] = []

    def changed(self, relative: str, unchanged_since_save: bool) -> bool:
        """Whether a file may differ from what the mod folder should hold."""
        if self.own:
            return not unchanged_since_save
        # A new folder needs every difference from the game, including ones an earlier mod held
        layer = self.collection.files.layer(relative)
        return not unchanged_since_save or (layer is not None and layer.kind is LayerKind.MOD)

    def put(self, relative: str, data: bytes, *, compressed: bool = False) -> None:
        path = self.target.joinpath(*relative.split("/"))
        game = self.collection.files.below(relative, LayerKind.MOD)
        if self.store(path, relative, game, data, compressed=compressed):
            self.written.append(relative)

    def put_table(self, inside: PurePosixPath, data: bytes) -> None:
        """Write a compressed table at a path inside the romfs, outside the opened folder."""
        path = romfs_folder(self.target, self.collection.inside).joinpath(*inside.parts)
        if self.store(path, inside.as_posix(), self.collection.game_file(inside), data, compressed=True):
            self.tables.append(inside.as_posix())

    def store(self, path: Path, name: str, game: Path | None, data: bytes, *, compressed: bool) -> bool:
        """Write data to path unless it equals the game's copy or what's there. Returns whether it was written."""
        if game is not None and _contents(game.read_bytes(), compressed) == data:
            if self.own and path.is_file():
                path.unlink()
                self.removed.append(name)
            return False
        if path.is_file() and _contents(path.read_bytes(), compressed) == data:
            return False
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            save_file(path, zstd.compress(data) if compressed else data)
        except OSError as error:
            raise WriteError(f"cannot write {name!r} into mod folder {str(self.target)!r}") from error
        return True


def _save_voice_tables(collection: Collection, writer: _Writer) -> None:
    """Write the voice table of each language with a voice line that differs from the game's recording.

    Add-on content keeps voice tables of its own, which a mod of the game can't change. Its lines are left out.
    """
    changes: dict[str, dict[int, bwav.Metadata]] = {}
    for file, relative in collection.streams.items():
        language = voice_tables.language_of(collection.inside / relative)
        if language is None:
            continue
        changes.setdefault(language, {})
        game = collection.files.below(relative, LayerKind.MOD)
        layer = collection.files.layer(relative)
        on_disk = not file.is_loaded and file.is_empty
        if game is None or (on_disk and layer is not None and layer.kind is not LayerKind.MOD):
            continue
        current = bwav.checked_metadata(stream_data(collection, file, relative, writer.serialized))
        with game.open("rb") as source:
            original = bwav.read_metadata(source)
        if _described(current) != _described(original):
            changes[language][original.checksum] = current
    for language, changed in changes.items():
        inside = voice_tables.table_path(language)
        game = collection.game_file(inside)
        if game is None:
            continue
        table = zstd.decompress(game.read_bytes())
        writer.put_table(inside, voice_tables.patched(table, changed) if changed else table)


def _described(metadata: bwav.Metadata) -> tuple[object, ...]:
    """The header values a voice table repeats."""
    return metadata.checksum, tuple(
        (
            channel.codec,
            channel.coefficients,
            channel.predictor,
            channel.history1,
            channel.history2,
            channel.sample_count,
            channel.offset,
        )
        for channel in metadata.channels
    )


def _save_resource_list(collection: Collection, writer: _Writer, large: list[str]) -> None:
    """Add the BARS resources that grew past the large size to the resource list that names large ones."""
    if not large:
        return
    folders = collection.romfs_folders()
    found = resource_lists.find(
        [folder for folder, kind in folders if kind in (LayerKind.BASE, LayerKind.UPDATE)],
        next((folder for folder, kind in folders if kind is LayerKind.MOD), None),
    )
    if found is None:
        return
    inside, path = found
    names = [PurePosixPath(collection.inside / relative).name for relative in large]
    updated = resource_lists.with_large(zstd.decompress(path.read_bytes()), names)
    if updated is not None:
        writer.put_table(inside, updated)


def stream_data(collection: Collection, file: SoundFile, relative: str, serialized: Serialized) -> bytes:
    """Return a stream file's current bytes, read from its file in the collection when they aren't held."""
    if not file.is_empty:
        return bytes(serialized.data(file))
    path = collection.files.path(relative)
    if path is None:
        raise WriteError(f"recording {relative!r} is missing from {str(collection.root)!r}")
    return path.read_bytes()


def _contents(data: bytes, compressed: bool) -> bytes:
    return zstd.decompress(data) if compressed and zstd.is_zstd(data) else data


def resource_data(resource: Resource, serialized: Serialized) -> bytes:
    """Write a BARS resource as it is now, with prefetch copies built again from changed stream files."""
    stored: dict[int, bytes] = {}
    entries = []
    for entry in resource.entries:
        record = entry.amta
        if bars.amta_name(record) != entry.name:
            if entry.prefetch is not None:
                raise WriteError(f"cannot rename {entry.sound.name!r} because its stream file is found by its name")
            record = amta.renamed(record, entry.name)
        file = entry.file
        changed = file.snapshot() is not entry.opened or file.is_loaded
        data: bytes | memoryview
        if entry.prefetch is None:
            data = stored.setdefault(id(file), bytes(serialized.data(file)))
        elif changed:
            full = bwav.read(serialized.data(file))
            data = bwav.write_prefetch(bwav.prefetch_of(full, bwav.read(entry.prefetch)))
        else:
            data = entry.prefetch
        # Edits made outside editing.py, like patches, still get the right loop flag.
        if changed and amta.is_version_5(record):
            loops = bwav.read(serialized.data(file)).channels[0].loop is not None
            record = amta.with_recording(record, loops=loops, peak=None)
        entries.append(bars.BarsEntry(entry.name, record, data))
    opened = resource.bars
    contents = bars.Bars(
        [*entries, *resource.fileless], opened.byte_order, opened.version, opened.additional_name_hashes, opened.trailer
    )
    return bars.write(contents)


def _check_outside_game(layers: list[Layer], target: Path) -> None:
    resolved = target.resolve()
    for layer in layers:
        if layer.kind is LayerKind.MOD:
            continue
        game = layer.folder.resolve()
        if resolved == game or resolved.is_relative_to(game) or game.is_relative_to(resolved):
            raise EditError(f"mod folder {str(target)!r} overlaps the game's folder {str(layer.folder)!r}")
