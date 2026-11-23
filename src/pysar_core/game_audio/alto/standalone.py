"""Save a BWAV or BARS file opened on its own, outside a game's romfs.

Such a file saves to itself like other single sound files, instead of into a mod folder (mods.py). A BARS also writes
the changed stream files of the recordings it prefetches, at the same paths beside it. Those paths are the ones
collections.full_recording_paths() lists. Saving into another folder or under another name copies every one of those
stream files, so the copy plays on its own. A Name_Stream folder takes the new name.

Saving over a stream file keeps undo working because replacing audio holds the file's original bytes first
(SoundArchive.replace_file_data()). Saving elsewhere holds every stream file's bytes before the collection moves.

save() picks between this and save_mod() for any Alto collection.
"""

from pathlib import Path

from pysar_core.errors import EditError, WriteError
from pysar_core.filesystem import StrPath, save_file
from pysar_core.formats import zstd
from pysar_core.game_audio.alto.collections import without_suffixes
from pysar_core.game_audio.alto.layers import Layer, LayeredFiles, LayerKind
from pysar_core.game_audio.alto.mods import resource_data, save_mod, stream_data
from pysar_core.game_audio.alto.resources import ZSTD_SUFFIX, Collection, layout_of, signature
from pysar_core.model.archive import SoundArchive
from pysar_core.model.files import Serialized


def is_standalone(archive: SoundArchive) -> bool:
    """Whether an Alto collection is one BWAV or BARS file outside a game's romfs."""
    collection = layout_of(archive)
    return (
        collection is not None
        and archive.path is not None
        and not archive.path.is_dir()
        and not collection.romfs_folders()
    )


def save(archive: SoundArchive, path: StrPath | None = None) -> None:
    """Save an Alto collection: a standalone file to path, anything else as a mod with path as its root folder."""
    if is_standalone(archive):
        save_standalone(archive, path)
    else:
        save_mod(archive, path)


def save_standalone(archive: SoundArchive, path: StrPath | None = None) -> None:
    """Write a standalone file to path, or to where it was opened, and mark the archive saved.

    A BARS saved as .bars.zs is compressed, and as .bars it isn't.

    Raises:
        EditError: If an edit is active or the archive isn't a standalone file.
        WriteError: If a setting can't be stored or a file can't be written.
    """
    if archive.history.editing:
        raise EditError("cannot save during an active archive edit")
    collection = layout_of(archive)
    if collection is None or not is_standalone(archive) or archive.path is None:
        raise EditError("archive isn't a BWAV or BARS file opened on its own")
    archive.check_storable()
    destination = Path(path) if path is not None else archive.path
    folder = destination.parent
    moved = folder.resolve() != collection.root.resolve()
    serialized = Serialized()

    if moved or destination.name != archive.path.name:
        # The collection finds its unchanged files in its new place from now on. These bytes keep undo and playback.
        for file in collection.streams:
            archive.hold_external_data(file)
    streams = {file: file.snapshot() for file in collection.streams}
    if collection.resources:
        [resource] = collection.resources
        data = resource_data(resource, serialized)
        _write(destination, zstd.compress(data) if destination.name.lower().endswith(ZSTD_SUFFIX) else data)
        old, new = f"{without_suffixes(resource.path)}_Stream/", f"{without_suffixes(destination.name)}_Stream/"
        for file, relative in collection.streams.items():
            target = new + relative[len(old) :] if relative.startswith(old) else relative
            if moved or target != relative or file.is_loaded or streams[file] is not collection.saved_streams.get(file):
                _write(folder.joinpath(*target.split("/")), stream_data(collection, file, relative, serialized))
            collection.streams[file] = target
        resource.path = destination.name
        resource.saved = signature(resource)
    else:
        [(file, relative)] = collection.streams.items()
        _write(destination, stream_data(collection, file, relative, serialized))
        collection.streams[file] = destination.name

    collection.saved_streams = streams
    archive.path = destination
    if moved:
        _move(collection, folder)
    archive.history.mark_saved()


def _move(collection: Collection, folder: Path) -> None:
    """Make the collection find its files in folder, where they were saved."""
    collection.root = folder
    collection.layers = [Layer(folder, LayerKind.BASE)]
    collection.files = LayeredFiles(collection.layers, scan=False)


def _write(path: Path, data: bytes) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        save_file(path, data)
    except OSError as error:
        raise WriteError(f"cannot write {str(path)!r}") from error
