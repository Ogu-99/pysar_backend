"""Apply NintendoWare version limits and playback defaults.

Family registration uses these functions to decide which settings can be stored or played. Retargeting initializes
stream tracks when the destination version requires them.
"""

from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any

from pysar_core.formats import FileKind
from pysar_core.formats.nw import sar
from pysar_core.formats.nw.common import family_of
from pysar_core.formats.support import FORMATS
from pysar_core.model.items import (
    DEFAULT_STREAM_BUFFER_TIMES,
    PlayerLimits,
    StreamSound,
    StreamSoundTrack,
    stereo_tracks,
)
from pysar_core.platform import Family, Platform
from pysar_core.sequence.commands import FULL_VOLUME
from pysar_core.versions import Feature, Version, VersionRange

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

_Settings = dict[tuple[type, str], tuple[Feature, Any]]


def _has_effect_sends(sound: StreamSound) -> bool:
    return any(sound.fx_sends)


# Entries hold absent-field defaults or predicates for detecting values that need unsupported fields.
UNSTORED_FIELDS: _Settings = {
    (StreamSound, "front_bypass"): (sar.STREAM_SOUND_FRONT_BYPASS, False),
    (StreamSound, "tracks"): (sar.STREAM_SOUND_TRACKS, None),
    (StreamSound, "pitch"): (sar.FULL_STREAM_SOUND_INFO, 1.0),
    (StreamSound, "main_send"): (sar.FULL_STREAM_SOUND_INFO, FULL_VOLUME),
    (StreamSound, "fx_sends"): (sar.FULL_STREAM_SOUND_INFO, _has_effect_sends),
    (StreamSound, "prefetch"): (sar.PREFETCH_STREAMS, None),
    (PlayerLimits, "stream_buffer_times"): (sar.STREAM_BUFFER_TIMES, DEFAULT_STREAM_BUFFER_TIMES),
}


TRACK_MIX = ("main_send", "fx_sends", "lpf_freq", "biquad_type", "biquad_value")
_DEFAULT_TRACK = StreamSoundTrack()
_DEFAULT_MIX = {name: getattr(_DEFAULT_TRACK, name) for name in TRACK_MIX}


# Early Wii U games store these fields but play fixed defaults.
IGNORED_FIELDS: _Settings = {
    (StreamSound, "pitch"): (sar.STREAM_SOUND_SENDS, 1.0),
    (StreamSound, "main_send"): (sar.STREAM_SOUND_SENDS, FULL_VOLUME),
    (StreamSound, "fx_sends"): (sar.STREAM_SOUND_SENDS, []),
    **{(StreamSoundTrack, name): (sar.STREAM_SOUND_SENDS, played) for name, played in _DEFAULT_MIX.items()},
}


def supports(version: Version) -> bool:
    versions = sar.VERSIONS.get(version.family) if version.family else None
    return versions is not None and version in versions


def file_versions(version: Version) -> dict[FileKind, VersionRange | None]:
    """Return the file versions an archive version reads, those of the Wii U and the Switch for both."""
    formats = FORMATS[version.family or Family.CTR]
    return {kind: file_format.versions for kind, file_format in formats.items() if kind is not FileKind.SOUND_ARCHIVE}


def platform_file_versions(platform: Platform) -> dict[FileKind, VersionRange | None]:
    """Return the file versions the platform's games read."""
    formats = FORMATS[family_of(platform)]
    return {
        kind: file_format.versions_on(platform)
        for kind, file_format in formats.items()
        if kind is not FileKind.SOUND_ARCHIVE
    }


def stores(version: Version, kind: type, name: str) -> bool:
    entry = _setting(kind, name, UNSTORED_FIELDS)
    return entry is None or entry[0].available_in(version)


def plays(version: Version, kind: type, name: str) -> bool:
    entry = _setting(kind, name, IGNORED_FIELDS)
    return entry is None or entry[0].available_in(version)


def played_value(archive: "SoundArchive", item: object, name: str) -> Any:
    """Return the game default for ignored fields and the stored value for other fields."""
    entry = _setting(type(item), name, IGNORED_FIELDS)
    if entry is None or entry[0].available_in(archive.version):
        return getattr(item, name)

    return entry[1]


def unstored_settings(archive: "SoundArchive") -> Iterator[tuple[object, str]]:
    """Yield settings the target archive version cannot encode."""
    version = archive.version
    for item, feature in _lacking(archive, UNSTORED_FIELDS, _differs):
        yield item, f"cannot store {feature.description!r} in archive version {str(version)!r}"

    if sar.FULL_STREAM_SOUND_INFO.available_in(version):
        return

    default_mix = _mix_of(_DEFAULT_TRACK)
    for sound in archive.sounds:
        if not isinstance(sound, StreamSound):
            continue

        if any(_mix_of(track) != default_mix for track in sound.tracks or []):
            yield sound, f"cannot store stream track sends and filters in archive version {str(version)!r}"


def _mix_of(track: StreamSoundTrack) -> tuple[Any, ...]:
    return tuple(_comparable(name, getattr(track, name)) for name in TRACK_MIX)


def _comparable(name: str, value: Any) -> Any:
    return _effect_sends(value) if name == "fx_sends" else value


def _effect_sends(sends: list[int]) -> list[int]:

    # Platforms with fewer effect buses omit trailing zero sends.
    end = len(sends)
    while end and sends[end - 1] == 0:
        end -= 1

    return sends[:end]


def _setting(kind: type, name: str, table: _Settings) -> tuple[Feature, Any] | None:
    for base in kind.__mro__:
        entry = table.get((base, name))
        if entry is not None:
            return entry

    return None


def _lacking(
    archive: "SoundArchive", table: _Settings, uses: Callable[[object, str, Any], bool]
) -> Iterator[tuple[object, Feature]]:
    version = archive.version
    lacking = {key: (feature, value) for key, (feature, value) in table.items() if not feature.available_in(version)}
    if not lacking:
        return

    for item in [*archive.sounds, archive.limits]:
        parts: list[object] = [item]
        if isinstance(item, StreamSound):
            parts += item.tracks or []

        # Feature objects contain dictionaries and cannot be deduplicated with a set.
        features: list[Feature] = []
        for part in parts:
            for (kind, name), (feature, value) in lacking.items():
                used = isinstance(part, kind) and uses(part, name, value)
                if used and feature not in features:
                    features.append(feature)

        for feature in features:
            yield item, feature


def _differs(item: object, name: str, loaded: object) -> bool:
    if callable(loaded):
        return bool(loaded(item))

    value: object = getattr(item, name)
    return value != loaded


def _plays_otherwise(item: object, name: str, played: object) -> bool:
    value: object = _comparable(name, getattr(item, name))
    instead: object = _comparable(name, played)
    return value != instead


def dropped_settings(archive: "SoundArchive") -> Iterator[tuple[object, str]]:
    return iter(())


def ignored_settings(archive: "SoundArchive") -> Iterator[tuple[object, str]]:
    """Yield stored settings the target game version ignores."""
    version = archive.version
    if not sar.FULL_STREAM_SOUND_INFO.available_in(version):
        return

    for item, feature in _lacking(archive, IGNORED_FIELDS, _plays_otherwise):
        yield item, f"ignores {feature.description!r} during playback for archive version {str(version)!r}"


def retarget(archive: "SoundArchive", old: Version, new: Version) -> None:
    """Create stereo channel pairs when the new archive version starts storing stream tracks."""
    if not sar.STREAM_SOUND_TRACKS.available_in(new):
        return

    for sound in archive.sounds:
        if isinstance(sound, StreamSound) and sound.tracks is None:
            archive.history.set(sound, "tracks", stereo_tracks(sound.channel_count))
