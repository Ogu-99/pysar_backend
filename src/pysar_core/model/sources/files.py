"""Locate and parse files used by archive sounds.

File data may be embedded or stored in companion folders. Missing embedded data can come from external group files.
Mario Kart 7 ships separate groups and Super Mario 3D World packs groups in SARCs.

Parsed raw-file contents are shared read-only snapshots. Files with editable parsed contents bypass this cache.
"""

from collections.abc import Collection
from pathlib import Path
from typing import TYPE_CHECKING, Any
from weakref import WeakKeyDictionary

from pysar_core.binary import Buffer
from pysar_core.errors import FormatError, RenderError
from pysar_core.filesystem import StrPath
from pysar_core.formats import Detected, FileKind
from pysar_core.formats.detection import detect
from pysar_core.formats.support import format_of
from pysar_core.model.external_files import ExternalFiles, external_files
from pysar_core.model.families import archive_format
from pysar_core.model.files import Serialized, SoundFile, StoredFile
from pysar_core.model.group_files import group_files_in
from pysar_core.model.items import Bank, Sound, describe
from pysar_core.sounds import SoundFormats, sound_formats

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

from ._cache import _put, _take

_GroupFileData = tuple[Path | None, dict[int, bytes | memoryview]]
_group_files: "WeakKeyDictionary[SoundArchive, _GroupFileData]" = WeakKeyDictionary()
_ParsedFile = tuple[StoredFile, tuple[object, Path | None], Any]
_parsed_files: "WeakKeyDictionary[SoundArchive, dict[int, _ParsedFile]]" = WeakKeyDictionary()
CACHED_FILES = 16


def file_data(archive: "SoundArchive", item: Sound | Bank, directory: ExternalFiles | StrPath | None) -> bytes:
    """Read an item's file from embedded data or companion storage.

    Args:
        directory: An explicit search root replaces the archive's companion folders. None uses the archive's folders.
    """
    file = item.file
    if file is None:
        raise RenderError(f"cannot read {describe(item)} without a file")

    return stored_file_data(archive, file, directory, item)


def stored_file_data(
    archive: "SoundArchive", file: StoredFile, directory: ExternalFiles | StrPath | None, user: object = None
) -> bytes:
    """Read a file while preferring unsaved data over companion bytes.

    Args:
        directory: None searches the archive folder and destinations retained by Save As.
        user: Item to identify in errors. None identifies the file itself.
    """
    user = user if user is not None else file
    stored = file.external_path
    if stored is None:
        return bytes(_stored_data(archive, file, user))

    if not file.is_empty:
        return file.data

    where = external_files(directory)
    if where is None:
        if archive.directory is None and not archive.external_folders:
            raise RenderError(f"cannot locate {stored!r} for {describe(user)}: archive folder is unknown")
        where = archive.external_files

    path = where.find(stored)
    if path is None:
        raise RenderError(f"cannot find companion {stored!r} for {describe(user)}")

    return path.read_bytes()


def _contents(
    archive: "SoundArchive", file: SoundFile | None, kinds: Collection[FileKind], item: object
) -> tuple[Any, SoundFormats]:

    if file is None or (file.is_external and file.is_empty):
        raise RenderError(f"cannot read {describe(item)}: embedded file data is missing")

    data = None if file.is_loaded else _stored_data(archive, file, item)
    if data is None or file.declared is not None:
        detected = file.detected
    else:
        detected = _detected(data)

    if detected is None or detected.kind not in kinds:
        kind = None if detected is None else detected.kind.name
        expected = sorted(kind.name for kind in kinds)
        raise RenderError(f"cannot read {describe(item)}: file kind is {kind!r}, expected {expected!r}")

    if data is None:
        contents = file.peek_contents()
    else:
        contents = _parsed(archive, file, detected, data)

    return contents, sound_formats(detected.family, detected.platform)


def _parsed(archive: "SoundArchive", file: StoredFile, detected: Detected, data: Buffer) -> Any:
    read_from = (file.snapshot(), archive.path)
    cached = _parsed_files.setdefault(archive, {})
    found = _take(cached, id(file))
    if found is not None and found[0] is file and found[1] == read_from:
        return found[2]

    contents = format_of(detected.family, detected.platform, detected.kind).read(data)
    _put(cached, id(file), (file, read_from, contents), CACHED_FILES)
    return contents


def _detected(data: bytes | memoryview) -> Detected | None:
    try:
        return detect(data)
    except FormatError:
        return None


def _stored_data(archive: "SoundArchive", file: StoredFile, item: object) -> bytes | memoryview:
    if not file.is_empty:
        return Serialized().data(file)

    data = _group_file_data(archive).get(id(file))
    if data is None:
        raise RenderError(f"cannot read {describe(item)}: no data in the archive or its group files")

    return data


def _group_file_data(archive: "SoundArchive") -> dict[int, bytes | memoryview]:
    cached = _group_files.get(archive)
    if cached is not None and cached[0] == archive.path:
        return cached[1]

    found: dict[int, bytes | memoryview] = {}
    folder = archive.directory
    if folder is not None:
        extension = FileKind.GROUP.extension(archive.family)
        names = {group.name for group in archive.groups}
        module = archive_format(archive.family, archive.platform)
        for name, contents in group_files_in(folder, extension):
            try:
                named = Path(name).stem in names
                if not named and module.group_of_group_file(archive, contents) is None:
                    continue

                files = module.files_in_group_file(archive, contents)
            except FormatError as error:
                raise FormatError(f"cannot read companion group {name!r}") from error

            for file, data in files:
                found.setdefault(id(file), data)

    _group_files[archive] = (archive.path, found)
    return found
