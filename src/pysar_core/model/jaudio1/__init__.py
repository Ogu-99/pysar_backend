"""Adapt JAudio1 AAF archives and their companion files to editable models.

The family registry uses these exports for loading and saving. Editing retains the loaded game's section layout and
sound categories. Companion writers emit changed files beside the AAF or into a mod folder.
"""

from typing import TYPE_CHECKING

from pysar_core.binary import Buffer
from pysar_core.errors import UnsupportedError
from pysar_core.model.files import StoredFile
from pysar_core.model.items import Group, GroupFile, StreamSound
from pysar_core.model.jaudio1.banks import replace_with_waves
from pysar_core.model.jaudio1.companion_writing import write_companions
from pysar_core.model.jaudio1.companions import attach_companions, root_in
from pysar_core.model.jaudio1.loading import load
from pysar_core.model.jaudio1.saving import save_parts
from pysar_core.model.jaudio1.sequences import decoded_code, dialect_of, is_se_engine, player_settings, se_code
from pysar_core.model.jaudio1.versions import (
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
    raise UnsupportedError("cannot write group files for JAudio1")


def stream_pans(archive: "SoundArchive", sound: StreamSound) -> list[float] | None:
    return None


def files_cut_off(archive: "SoundArchive") -> list[StoredFile]:
    return []


def files_after_cut(archive: "SoundArchive") -> list[GroupFile]:
    return []


__all__ = [
    "attach_companions",
    "attach_group_file",
    "decoded_code",
    "dialect_of",
    "dropped_settings",
    "file_versions",
    "files_after_cut",
    "files_cut_off",
    "files_in_group_file",
    "group_file_data",
    "group_of_group_file",
    "ignored_settings",
    "is_se_engine",
    "load",
    "played_value",
    "player_settings",
    "plays",
    "replace_with_waves",
    "retarget",
    "root_in",
    "save_parts",
    "se_code",
    "stores",
    "stream_pans",
    "supports",
    "unattached_groups",
    "unstored_settings",
    "write_companions",
]
