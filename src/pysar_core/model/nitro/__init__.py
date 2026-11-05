"""Adapt Nitro SDAT archives to the editable model.

The family registry uses this package for loading and saving DS sound archives. Version policies and bank replacement
share the same interface as other archive families. Nitro groups contain load requests rather than external files.
"""

from typing import TYPE_CHECKING

from pysar_core.binary import Buffer
from pysar_core.errors import UnsupportedError
from pysar_core.model.files import StoredFile
from pysar_core.model.items import Group, GroupFile
from pysar_core.model.loaders import attach_companions, player_settings, root_in, stream_pans
from pysar_core.model.nitro.loading import load
from pysar_core.model.nitro.saving import save_parts
from pysar_core.model.nitro.versions import (
    dropped_settings,
    file_versions,
    ignored_settings,
    played_value,
    plays,
    retarget,
    stores,
    supports,
    unstored_settings,
)
from pysar_core.model.nitro.wave_files import replace_with_waves

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


def files_in_group_file(archive: "SoundArchive", data: Buffer) -> list[tuple[StoredFile, bytes | memoryview]]:
    return []


def group_of_group_file(archive: "SoundArchive", data: Buffer) -> Group | None:
    return None


def unattached_groups(archive: "SoundArchive") -> list[Group]:
    return []


def attach_group_file(archive: "SoundArchive", data: Buffer, path: str) -> Group | None:
    return None


def group_file_data(archive: "SoundArchive", group: Group) -> bytes:
    """Reject external group serialization because SDAT groups store only load requests."""
    raise UnsupportedError("the DS does not support external group files")


def files_cut_off(archive: "SoundArchive") -> list[StoredFile]:
    return []


def files_after_cut(archive: "SoundArchive") -> list[GroupFile]:
    return []


__all__ = [
    "attach_companions",
    "attach_group_file",
    "dropped_settings",
    "file_versions",
    "files_after_cut",
    "files_cut_off",
    "files_in_group_file",
    "group_file_data",
    "group_of_group_file",
    "ignored_settings",
    "load",
    "played_value",
    "player_settings",
    "plays",
    "replace_with_waves",
    "retarget",
    "root_in",
    "save_parts",
    "stores",
    "stream_pans",
    "supports",
    "unattached_groups",
    "unstored_settings",
]
