"""Describe version-dependent Wii archive settings.

The family registry uses these hooks for validation and playback defaults. retarget() records changes needed to
preserve playback when track allocation or ignored settings change between archive versions.
"""

from collections.abc import Callable, Iterator
from dataclasses import MISSING, fields, is_dataclass
from typing import TYPE_CHECKING, Any

from pysar_core.formats import FileKind
from pysar_core.formats.nw4r import rsar
from pysar_core.formats.nw4r.rsar import CHANNELS_FROM_STREAM
from pysar_core.model.files import SoundFile
from pysar_core.model.items import (
    PAN_CURVE_SQRT,
    PAN_MODE_BALANCE,
    PlayerLimits,
    SequenceSound,
    Sound,
    Sound3D,
    StreamSound,
    WaveSound,
)
from pysar_core.model.nw4r.sequences import (
    reserves_other_tracks,
    start_after_alloctrack,
    start_on_alloctrack,
    starts_on_alloctrack,
)
from pysar_core.versions import Feature, Version, VersionRange

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

_Settings = dict[tuple[type, str], tuple[Feature, Any]]

# These fields remain stored before support was added but playback uses fixed values.
IGNORED_FIELDS: _Settings = {
    (Sound, "pan_mode"): (rsar.PAN_MODES, PAN_MODE_BALANCE),
    (Sound, "pan_curve"): (rsar.PAN_MODES, PAN_CURVE_SQRT),
    (SequenceSound, "release_priority_fix"): (rsar.RELEASE_PRIORITY_FIX, False),
    (WaveSound, "release_priority_fix"): (rsar.RELEASE_PRIORITY_FIX, False),
}


def supports(version: Version) -> bool:
    return rsar.supports(version)


def file_versions(version: Version) -> dict[FileKind, VersionRange | None]:
    for archives, files in rsar.FILE_VERSIONS.items():
        if version in archives:
            return files

    return {}


def _has_3d_settings(sound: Sound) -> bool:
    return sound.sound_3d is not None and sound.sound_3d != Sound3D()


def _has_user_params(sound: Sound) -> bool:
    return any(sound.user_params)


UNSTORED_FIELDS: _Settings = {
    (Sound, "remote_filter"): (rsar.REMOTE_FILTERS, 0),
    (Sound, "user_params"): (rsar.USER_PARAMS, _has_user_params),
    (Sound, "actor_player_id"): (rsar.ACTOR_PLAYERS, 0),
    (Sound, "sound_3d"): (rsar.SOUND_3D_PARAMS, _has_3d_settings),
    (StreamSound, "track_flags"): (rsar.TRACK_ALLOCATION, 1),
    (StreamSound, "start_position"): (rsar.STREAM_START_POSITIONS, 0),
    (WaveSound, "track_count"): (rsar.TRACK_ALLOCATION, 1),
    (SoundFile, "external_path"): (rsar.EXTERNAL_FILES, None),
}

DROPPED_FIELDS: _Settings = {
    (SequenceSound, "track_flags"): (rsar.TRACK_ALLOCATION, reserves_other_tracks),
    (StreamSound, "channel_count"): (rsar.TRACK_ALLOCATION, CHANNELS_FROM_STREAM),
    (SoundFile, "external_size"): (rsar.FILE_SIZES, 0),
    **{(PlayerLimits, limit.name): (rsar.PLAYER_LIMITS, limit.default) for limit in fields(PlayerLimits)},
}


def stores(version: Version, kind: type, name: str) -> bool:
    entry = _setting(kind, name, UNSTORED_FIELDS, DROPPED_FIELDS)
    return entry is None or entry[0].available_in(version)


def plays(version: Version, kind: type, name: str) -> bool:
    entry = _setting(kind, name, IGNORED_FIELDS)
    return entry is None or entry[0].available_in(version)


def played_value(archive: "SoundArchive", item: object, name: str) -> Any:
    entry = _setting(type(item), name, IGNORED_FIELDS)
    if entry is None or entry[0].available_in(archive.version):
        return getattr(item, name)

    return entry[1]


def unstored_settings(archive: "SoundArchive") -> Iterator[tuple[object, str]]:
    version = archive.version
    for item, feature in _lacking(archive, UNSTORED_FIELDS, _differs):
        yield item, f"uses {feature.description} unsupported by archive version {str(version)!r}"


def dropped_settings(archive: "SoundArchive") -> Iterator[tuple[object, str]]:
    version = archive.version
    for item, feature in _lacking(archive, DROPPED_FIELDS, _differs):
        yield (item, f"uses {feature.description} omitted when saving archive version {str(version)!r}")


def ignored_settings(archive: "SoundArchive") -> Iterator[tuple[object, str]]:
    version = archive.version
    for item, feature in _lacking(archive, IGNORED_FIELDS, _plays_otherwise):
        yield (item, f"uses {feature.description} ignored by archive version {str(version)!r}")


def _setting(kind: type, name: str, *tables: _Settings) -> tuple[Feature, Any] | None:
    for base in kind.__mro__:
        for table in tables:
            entry = table.get((base, name))
            if entry is not None:
                return entry

    return None


def _lacking(
    archive: "SoundArchive", table: _Settings, uses: Callable[[object, str, Any], bool]
) -> Iterator[tuple[object, Feature]]:
    version = archive.version
    for item in [*archive.sounds, *archive.files, archive.limits]:
        features = {
            feature: None
            for (kind, name), (feature, value) in table.items()
            if isinstance(item, kind) and not feature.available_in(version) and uses(item, name, value)
        }
        for feature in features:
            yield item, feature


def _differs(item: object, name: str, loaded: object) -> bool:
    if callable(loaded):
        return bool(loaded(item))

    value: object = getattr(item, name)
    return value != loaded


def _plays_otherwise(item: object, name: str, played: object) -> bool:
    value: object = getattr(item, name)
    default: object = _default_of(item, name)
    return value != played and value != default


def _default_of(item: object, name: str) -> Any:
    if not is_dataclass(item):
        raise TypeError(f"expected a dataclass, got {type(item).__name__!r}")

    member = item.__dataclass_fields__[name]
    if member.default_factory is not MISSING:
        return member.default_factory()

    return member.default


def retarget(archive: "SoundArchive", old: Version, new: Version) -> None:
    """Record playback-preserving setting and entry-offset changes through archive history."""
    history = archive.history
    for sound in archive.sounds:
        for (kind, name), (feature, played) in IGNORED_FIELDS.items():
            became_playable = feature.available_in(new) and not feature.available_in(old)
            if became_playable and isinstance(sound, kind) and getattr(sound, name) != played:
                history.set(sound, name, played)

    on_alloctrack = starts_on_alloctrack(new)
    if on_alloctrack == starts_on_alloctrack(old):
        return

    for sound in archive.sounds:
        if not isinstance(sound, SequenceSound):
            continue

        if on_alloctrack:
            start_on_alloctrack(history, sound)
        else:
            start_after_alloctrack(history, sound)
