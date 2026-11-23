"""Open sound files and containers through the application API.

open() reuses existing handles and wraps newly loaded models. A ROM with one sound archive opens that archive directly.
Other ROMs remain containers. open_data() opens a sound file from a caller's buffer without copying it.
open_audio_collection() loads Alto recordings. diagnose_file() reads a damaged archive that open() refuses.
Safe mode is opt-in.
"""

from dataclasses import dataclass
from pathlib import Path

from pysar_core import containers, opening
from pysar_core.binary import Buffer
from pysar_core.errors import FormatError
from pysar_core.filesystem import FileSource, StrPath, read_file
from pysar_core.formats import nds, zstd
from pysar_core.game_audio.alto.collections import load_audio_collection
from pysar_core.handles.archive import Archive
from pysar_core.handles.containers import Container
from pysar_core.handles.files import File
from pysar_core.model import diagnosis
from pysar_core.model.archive import SoundArchive
from pysar_core.model.findings import Finding
from pysar_core.model.loose_files import LooseFile
from pysar_core.model.opening import root_of
from pysar_core.platform import Platform

Openable = Archive | File | SoundArchive | LooseFile | containers.Container | FileSource


@dataclass(frozen=True, slots=True)
class Diagnosis:
    """The findings of a file and the archive read from it.

    Attributes:
        archive: What could be read, with its findings attached like those of open(). None when nothing usable remains.
    """

    findings: list[Finding]
    archive: Archive | None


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

    return open_data(data, path)


def open_data(data: Buffer, path: Path | None = None) -> Archive | File:
    """Open a sound file's bytes as if read from path. Companion files resolve relative to path.

    Contiguous buffers are borrowed as byte views. Keep their contents unchanged while the result is in use.
    Use open() for ROMs and other containers.
    """
    opened = opening.open_data(data, path)
    return Archive(opened) if isinstance(opened, SoundArchive) else File.of(opened)


def diagnose_file(
    source: FileSource | Buffer, *, reference: Archive | SoundArchive | None = None, inner: str | None = None
) -> Diagnosis:
    """Read a sound archive past its damage and list its defects.

    Use it when open() fails or when a user asks to check a file. Damage never raises. Lost files and references are
    skipped and listed as findings. Repair the result with Archive.repair(). An archive from a ROM or container keeps
    opened_from, so save_into_container() writes it back.

    Args:
        source: An archive file or folder of any family, a DS ROM, a container or their bytes.
        reference: An earlier good copy of the archive, like the game's original. Lost values it holds get fixes.
        inner: The archive's name inside a ROM or container, as Container.sound_archive() takes it. None picks the
            only one.

    Raises:
        NotFoundError: If a path doesn't exist, a folder holds no archive or inner names no archive.
        ArgumentError: If a ROM or container holds several archives and inner is None.
    """
    model = reference.model if isinstance(reference, Archive) else reference
    found = diagnosis.diagnose_file(source, reference=model, inner=inner)
    return Diagnosis(found.findings, None if found.archive is None else Archive(found.archive))
