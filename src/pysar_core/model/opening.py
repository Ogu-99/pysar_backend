"""Load editable archives from bytes or filesystem sources.

open_archive() resolves archive folders and DS ROMs before calling the family adapter. Disk sources also attach
companion and group files. Contiguous memoryviews are borrowed as byte views and must remain unchanged while open.
"""

from pathlib import Path

from pysar_core.binary import Buffer, view_of
from pysar_core.errors import ArgumentError, FormatError, NotFoundError
from pysar_core.filesystem import ContainedPath, FileSource, read_file
from pysar_core.formats import Detected, FileKind, nds, yaz0
from pysar_core.formats.detection import detect
from pysar_core.formats.support import Target
from pysar_core.model.archive import SoundArchive
from pysar_core.model.families import archive_format, attach_companions, root_in
from pysar_core.model.group_files import attach_group_files


def open_archive(source: FileSource | memoryview) -> SoundArchive:
    """Load an archive and attach available companion files.

    Folders resolve to an archive root. ROM inputs must contain exactly one sound archive. Memoryviews must be
    contiguous and remain unchanged while the archive is open.
    """
    data: Buffer
    if isinstance(source, memoryview):
        data, path = source, None
    else:
        data, path = read_file(root_of(source))

    return archive_of(data, path)


def root_of(source: FileSource) -> FileSource:
    """Resolve archive folders without changing other sources.

    Raises:
        NotFoundError: If a directory contains no recognized archive root.
    """
    if isinstance(source, bytes | bytearray):
        return source

    folder = Path(source)
    if not folder.is_dir():
        return source

    root = root_in(folder)
    if root is None:
        raise NotFoundError(f"folder {str(folder)!r} contains no sound archive")

    return root


def is_compressed_archive(data: Buffer) -> bool:
    data = view_of(data).cast("B")
    return yaz0.is_yaz0(data) and _detected(data).kind is FileKind.SOUND_ARCHIVE


def archive_of(data: Buffer, path: Path | None = None) -> SoundArchive:
    """Dispatch bytes to an archive loader.

    ROM-contained archives are copied to avoid retaining the whole ROM. Their opened_from records the container.
    The family adapter preserves Yaz0 compression. path sets the companion search directory.
    """
    data = view_of(data).cast("B")
    if nds.is_nds(data):
        return _rom_archive(data, path)

    detected = _detected(data)
    if detected.kind is not FileKind.SOUND_ARCHIVE:
        raise FormatError(f"expected a sound archive, got file signature {detected.magic!r}")

    archive = SoundArchive(Target.newest(detected.platform, detected.family))
    archive_format(detected.family, detected.platform).load(archive, data)
    archive.path = path
    attach_group_files(archive)
    attach_companions(archive)
    return archive


def _detected(data: Buffer) -> Detected:
    return detect(yaz0.decompress(data) if yaz0.is_yaz0(data) else data)


def _rom_archive(data: Buffer, path: Path | None) -> SoundArchive:
    rom = nds.read(data)
    names = rom.sound_archives
    source = "ROM" if path is None else f"ROM {str(path)!r}"
    if not names:
        raise NotFoundError(f"no sound archive found in {source}")

    if len(names) > 1:
        raise ArgumentError(
            f"expected one sound archive in {source}, found {len(names)}: {names!r}. "
            "Use pysar_core.open() to choose one"
        )

    name = names[0]
    archive = archive_of(bytes(rom.file(name)))
    if path is not None:
        archive.opened_from = ContainedPath(path, name)

    return archive
