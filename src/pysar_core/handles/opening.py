"""Open sound files and containers through the application API.

open() reuses existing handles and wraps newly loaded models. A ROM with one sound archive opens that archive directly.
Other ROMs remain containers. open_audio_collection() loads Alto recordings. Safe mode is opt-in.
"""

from pysar_core import containers, opening
from pysar_core.errors import FormatError
from pysar_core.filesystem import FileSource, StrPath, read_file
from pysar_core.formats import nds, zstd
from pysar_core.game_audio.alto.collections import load_audio_collection
from pysar_core.handles.archive import Archive
from pysar_core.handles.containers import Container
from pysar_core.handles.files import File
from pysar_core.model.archive import SoundArchive
from pysar_core.model.loose_files import LooseFile
from pysar_core.model.opening import root_of
from pysar_core.platform import Platform

Openable = Archive | File | SoundArchive | LooseFile | containers.Container | FileSource


def open(source: Openable, *, safe: bool = False) -> Archive | File | containers.Container:
    """Open a file source or reuse an existing application object.

    Args:
        safe: Enable archive edit checks. False preserves the setting of an existing archive.
    """
    opened = _opened(source)
    if safe and isinstance(opened, Archive):
        opened.safe_mode = True

    return opened


def open_archive(source: Openable, *, safe: bool = False) -> Archive:
    """Open an archive and reject other file kinds.

    Raises:
        FormatError: If the source opens as a standalone file or container.
    """
    opened = open(source, safe=safe)
    if not isinstance(opened, Archive):
        raise FormatError(f"expected a sound archive, got {type(opened).__name__!r}")

    return opened


def open_audio_collection(source: StrPath, *, platform: Platform | None = None, mod: StrPath | None = None) -> Archive:
    """Load Alto recordings and resolve BARS prefetch entries to full BWAV files.

    A folder inside a game's romfs opens with the game's updates and add-on content layered over it.

    Args:
        platform: Switch or Switch 2. None uses Switch because the resource format does not identify the console.
        mod: A mod folder whose files replace the game's, like one an earlier save wrote. None opens the game alone.
    """
    return Archive(load_audio_collection(source, platform=platform, mod=mod))


def _opened(source: Openable) -> Archive | File | containers.Container:
    if isinstance(source, Archive | File | containers.Container):
        return source

    if isinstance(source, LooseFile):
        return File.of(source)

    if isinstance(source, SoundArchive):
        return Archive(source)

    data, path = read_file(root_of(source))
    container = Container.read_if_container(data)
    if container is not None:
        container.path = path
        if isinstance(container.contents, nds.Rom) and container.compressed is None:
            names = container.contents.sound_archives
            if len(names) == 1:
                return container.sound_archive(names[0])
        return container

    if zstd.is_zstd(data):
        raise FormatError("zstandard data does not contain a supported container")

    opened = opening.open_data(data, path)
    return Archive(opened) if isinstance(opened, SoundArchive) else File.of(opened)
