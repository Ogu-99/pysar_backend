"""Adapt JAudio2 archives to the model family interface.

The registry uses these exports for BAA archives and their companion files. JAudio2 has no standalone group files.
"""

from typing import TYPE_CHECKING

from pysar_core.binary import Buffer
from pysar_core.errors import UnsupportedError
from pysar_core.model.files import StoredFile
from pysar_core.model.items import Group, GroupFile, StreamSound
from pysar_core.model.jaudio2.banks import replace_with_waves
from pysar_core.model.jaudio2.companion_writing import write_companions
from pysar_core.model.jaudio2.companions import attach_companions, root_in
from pysar_core.model.jaudio2.loading import load
from pysar_core.model.jaudio2.saving import save_parts
from pysar_core.model.jaudio2.sequences import player_settings
from pysar_core.model.jaudio2.versions import (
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

# JAUStdSoundInfo stores two pan bits per channel. Values 0 and 1 both leave the channel centered.
CHANNEL_PANS = (0.5, 0.5, 0.0, 1.0)
CHANNEL_BITS = 2
CHANNEL_MASK = 0b11
CONTROLLED_CHANNELS = 8


def files_in_group_file(archive: "SoundArchive", data: Buffer) -> list[tuple[StoredFile, bytes | memoryview]]:
    return []


def group_of_group_file(archive: "SoundArchive", data: Buffer) -> Group | None:
    return None


def unattached_groups(archive: "SoundArchive") -> list[Group]:
    return []


def attach_group_file(archive: "SoundArchive", data: Buffer, path: str) -> Group | None:
    return None


def group_file_data(archive: "SoundArchive", group: Group) -> bytes:
    raise UnsupportedError("cannot write a group file for JAudio2")


def stream_pans(archive: "SoundArchive", sound: StreamSound) -> list[float] | None:
    control = sound.channel_control
    if control is None:
        return None

    pans = []
    for channel in range(CONTROLLED_CHANNELS):
        bits = control >> (CHANNEL_BITS * channel) & CHANNEL_MASK
        pans.append(CHANNEL_PANS[bits])

    return pans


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
    "write_companions",
]
