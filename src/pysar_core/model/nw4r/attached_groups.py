"""Provide the family hooks for unsupported external Wii groups.

Wii groups embed their files in the archive. Discovery hooks return empty results because this adapter cannot attach
standalone group files. Exporting an external group raises UnsupportedError.
"""

from typing import TYPE_CHECKING

from pysar_core.binary import Buffer
from pysar_core.errors import UnsupportedError
from pysar_core.model.files import StoredFile
from pysar_core.model.items import Group, GroupFile

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


def files_cut_off(archive: "SoundArchive") -> list[StoredFile]:
    return []


def files_after_cut(archive: "SoundArchive") -> list[GroupFile]:
    return []


def files_in_group_file(archive: "SoundArchive", data: Buffer) -> list[tuple[StoredFile, bytes | memoryview]]:
    return []


def group_of_group_file(archive: "SoundArchive", data: Buffer) -> Group | None:
    return None


def unattached_groups(archive: "SoundArchive") -> list[Group]:
    return []


def attach_group_file(archive: "SoundArchive", data: Buffer, path: str) -> Group | None:
    return None


def group_file_data(archive: "SoundArchive", group: Group) -> bytes:
    raise UnsupportedError(f"cannot export Wii group {group.name!r} as a standalone file")
