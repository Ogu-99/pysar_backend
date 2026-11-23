"""Open sound files as editable archive or standalone models.

open() accepts file sources and existing models. Archive wrappers expose their model through the same entry point.
Model loading lives in model.opening. Public handle construction lives in handles.opening.
"""

from pathlib import Path
from typing import Protocol, runtime_checkable

from pysar_core.binary import Buffer, view_of
from pysar_core.codec import aac
from pysar_core.codec.audio import Audio
from pysar_core.errors import FormatError
from pysar_core.filesystem import FileSource, read_file
from pysar_core.formats import FileKind, bars, darc, garc, nds, nxopus, rarc, sarc, yaz0
from pysar_core.formats.detection import detect
from pysar_core.formats.support import format_of
from pysar_core.model.archive import SoundArchive
from pysar_core.model.loose_files import LooseFile
from pysar_core.model.opening import archive_of, is_compressed_archive, root_of
from pysar_core.platform import Family, Platform


@runtime_checkable
class ArchiveWrapper(Protocol):
    @property
    def model(self) -> SoundArchive: ...


Source = SoundArchive | LooseFile | ArchiveWrapper | FileSource


def model_of(archive: SoundArchive | ArchiveWrapper) -> SoundArchive:
    return archive if isinstance(archive, SoundArchive) else archive.model


def opened(source: Source | Audio) -> SoundArchive | LooseFile | Audio:
    return source if isinstance(source, Audio) else open(source)


def open(source: Source, *, safe: bool = False) -> SoundArchive | LooseFile:
    """Open or reuse a model.

    Args:
        safe: Enable edit checks on archive models. False leaves an existing model's setting unchanged.
    """
    result = _open_source(source)
    if safe and isinstance(result, SoundArchive):
        result.safe_mode = True

    return result


def _open_source(source: Source) -> SoundArchive | LooseFile:
    if isinstance(source, SoundArchive | LooseFile):
        return source

    if isinstance(source, ArchiveWrapper):
        return source.model

    data, path = read_file(root_of(source))
    return open_data(data, path)


def open_data(data: Buffer, path: Path | None = None) -> SoundArchive | LooseFile:
    """Read a sound file and resolve companion files relative to path.

    Contiguous buffers are borrowed as byte views. Keep their contents unchanged while the model is in use.
    """
    data = view_of(data)
    data = data.cast("B") if data.c_contiguous else memoryview(data.tobytes())
    if nds.is_nds(data) or is_compressed_archive(data):
        return archive_of(data, path)

    containers = (sarc.is_sarc, bars.is_bars, darc.is_darc, garc.is_garc, rarc.is_rarc)
    if any(is_container(data) for is_container in containers) or yaz0.is_yaz0(data):
        raise FormatError(
            f"expected a sound file, got container signature {bytes(data[:4])!r}. "
            "Use pysar_core.containers.open_container() to open it"
        )

    if aac.is_adts(data):
        # A damaged file is refused here, not when it plays. Its frames must fill it.
        aac.frame_count(data)
        # ADTS names no console. NintendoWare plays AAC streams on the Wii U.
        return LooseFile(Family.CAFE, Platform.WII_U, FileKind.STREAM, aac.AdtsFile(bytes(data)), path)

    if nxopus.is_nx_opus(data):
        # A damaged file is refused here, not when it plays
        nxopus.read(data)
        # Switch games of the Wii U's NintendoWare family play these as stream files
        return LooseFile(Family.CAFE, Platform.SWITCH, FileKind.STREAM, nxopus.OpusFile(bytes(data)), path)

    detected = detect(data)
    if detected.kind is FileKind.SOUND_ARCHIVE:
        return archive_of(data, path)

    family, platform = detected.family, detected.platform
    contents = format_of(family, platform, detected.kind).read(data)
    return LooseFile(family, platform, detected.kind, contents, path)
