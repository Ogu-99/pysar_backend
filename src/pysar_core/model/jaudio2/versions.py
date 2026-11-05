"""Expose JAudio2 storage and playback policies.

The family registry uses these functions for version checks and validation. Playback volume also includes the game
profile and any game-specific override.
"""

from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, Any

from pysar_core.errors import UnsupportedError
from pysar_core.formats import FileKind
from pysar_core.formats.jaudio.common import VERSIONS
from pysar_core.formats.kinds import JAUDIO_NAMES
from pysar_core.model.items import SequenceSound, Sound, StreamSound
from pysar_core.model.jaudio2.layout import layout_of
from pysar_core.model.jaudio_game.profiles import UNKNOWN
from pysar_core.platform import Family
from pysar_core.sequence.commands import FULL_VOLUME
from pysar_core.versions import Version, VersionRange

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

TABLE_FULL_VOLUME = 255


def supports(version: Version) -> bool:
    return version in VERSIONS


def file_versions(version: Version) -> Mapping[FileKind, VersionRange | None]:
    return {kind: VERSIONS for kind in JAUDIO_NAMES if kind is not FileKind.SOUND_ARCHIVE}


def stores(version: Version, kind: type, name: str) -> bool:
    return True


def plays(version: Version, kind: type, name: str) -> bool:
    return True


def played_value(archive: "SoundArchive", item: object, name: str) -> Any:
    value = getattr(item, name)
    if name != "volume" or not isinstance(item, Sound):
        return value

    # Galaxy 2 can override the sound-table volume through BgmParam.
    from pysar_core.model.jaudio_game.music import bgm_volume

    stated = bgm_volume(archive, item)
    if stated is not None:
        value = stated

    return value / TABLE_FULL_VOLUME * master_volume(archive, item) * FULL_VOLUME


def master_volume(archive: "SoundArchive", sound: Sound) -> float:
    layout = layout_of(archive)
    game = UNKNOWN[Family.JAUDIO2] if layout is None else layout.game
    if isinstance(sound, StreamSound):
        return game.volumes.streams

    if is_effect(sound):
        player = sound.player
        return game.volumes.of_effects(None if player is None else player.name)

    return game.volumes.music


def is_effect(sound: Sound) -> bool:
    file = sound.file
    if not isinstance(sound, SequenceSound) or file is None:
        return False

    return file.kind is FileKind.SEQUENCE_COLLECTION


def unstored_settings(archive: "SoundArchive") -> Iterator[tuple[object, str]]:
    from pysar_core.model.jaudio2.storing import unstorable

    return unstorable(archive)


def dropped_settings(archive: "SoundArchive") -> Iterator[tuple[object, str]]:
    from pysar_core.model.jaudio2.names import renamed

    return renamed(archive)


def ignored_settings(archive: "SoundArchive") -> Iterator[tuple[object, str]]:
    return iter(())


def retarget(archive: "SoundArchive", old: Version, new: Version) -> None:
    if new != old:
        raise UnsupportedError(f"cannot retarget JAudio2 from version {str(old)!r} to {str(new)!r}")
