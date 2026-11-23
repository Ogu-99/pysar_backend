"""Expose Alto sound collections through the archive model.

This adapter supplies format versions and capability checks. The game_audio.alto package loads, edits and saves
collections. A collection has no archive file of its own. It saves its changed files as a mod (game_audio.alto.mods).
"""

from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, Any

from pysar_core.binary import Buffer, Parts
from pysar_core.errors import UnsupportedError
from pysar_core.formats import FileKind
from pysar_core.model.files import SoundFile, StoredFile
from pysar_core.model.items import Group, GroupFile, StreamSound
from pysar_core.model.loaders import attach_companions as attach_companions
from pysar_core.model.loaders import player_settings as player_settings
from pysar_core.model.loaders import root_in as root_in
from pysar_core.model.loaders import stream_pans as stream_pans
from pysar_core.versions import Version, VersionRange

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

NO_ARCHIVE_FILE = "alto collections have no archive file. Save them as a mod with save_mod()"
UNSUPPORTED = "alto collections don't support this edit"


def load(archive: "SoundArchive", data: Buffer, *, tolerant: bool = False) -> None:
    raise UnsupportedError("cannot open Alto resources as sound archives. Use open_audio_collection()")


def save_parts(archive: "SoundArchive", *, reuse_file_block: bool = True) -> Parts:
    raise UnsupportedError(NO_ARCHIVE_FILE)


def supports(version: Version) -> bool:
    return version.major == 1


def file_versions(version: Version) -> Mapping[FileKind, VersionRange | None]:
    return {FileKind.STREAM: VersionRange(Version(1, 0), Version(1, 0))}


def stores(version: Version, kind: type, name: str) -> bool:
    # BARS entries store their names. Everything else a collection stores lives in its recordings.
    return kind is StreamSound and name == "name"


def plays(version: Version, kind: type, name: str) -> bool:
    return True


def played_value(archive: "SoundArchive", item: object, name: str) -> Any:
    return getattr(item, name)


def unstored_settings(archive: "SoundArchive") -> Iterator[tuple[object, str]]:
    return iter(())


def dropped_settings(archive: "SoundArchive") -> Iterator[tuple[object, str]]:
    return iter(())


def ignored_settings(archive: "SoundArchive") -> Iterator[tuple[object, str]]:
    return iter(())


def retarget(archive: "SoundArchive", old: Version, new: Version) -> None:
    raise UnsupportedError(UNSUPPORTED)


def replace_with_waves(archive: "SoundArchive", file: SoundFile, data: bytes, waves: bytes) -> None:
    raise UnsupportedError(UNSUPPORTED)


def files_in_group_file(archive: "SoundArchive", data: Buffer) -> list[tuple[StoredFile, bytes | memoryview]]:
    return []


def group_of_group_file(archive: "SoundArchive", data: Buffer) -> Group | None:
    return None


def unattached_groups(archive: "SoundArchive") -> list[Group]:
    return []


def attach_group_file(archive: "SoundArchive", data: Buffer, path: str) -> Group | None:
    raise UnsupportedError(UNSUPPORTED)


def group_file_data(archive: "SoundArchive", group: Group) -> bytes:
    raise UnsupportedError(UNSUPPORTED)


def files_cut_off(archive: "SoundArchive") -> list[StoredFile]:
    return []


def files_after_cut(archive: "SoundArchive") -> list[GroupFile]:
    return []
