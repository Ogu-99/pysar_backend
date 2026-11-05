"""Expose JAudio1 storage limits through the archive family interface.

JAudio1 supports one format version. Effective playback values depend on each sound category's record flags.
Validation reports unrepresentable edits and warns about names or settings that the format cannot retain.
"""

from collections.abc import Iterator, Mapping
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from pysar_core.errors import UnsupportedError
from pysar_core.formats import FileKind
from pysar_core.formats.jaudio import sound_table
from pysar_core.formats.jaudio.common import VERSIONS
from pysar_core.formats.kinds import JAUDIO1_NAMES
from pysar_core.model.items import Sound, StreamSound
from pysar_core.model.jaudio1.ids import categories_of, place_of
from pysar_core.model.jaudio1.layout import layout_of
from pysar_core.model.jaudio1.saving import problems
from pysar_core.model.jaudio1.tables import EFFECT_NAME, FORMAT_PITCH, FORMAT_VOLUME, format_of
from pysar_core.sequence.commands import FULL_VOLUME
from pysar_core.versions import Version, VersionRange

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


def supports(version: Version) -> bool:
    return version in VERSIONS


def file_versions(version: Version) -> Mapping[FileKind, VersionRange | None]:
    return {kind: VERSIONS for kind in JAUDIO1_NAMES if kind is not FileKind.SOUND_ARCHIVE}


def stores(version: Version, kind: type, name: str) -> bool:
    return True


def plays(version: Version, kind: type, name: str) -> bool:
    return True


def played_value(archive: "SoundArchive", item: object, name: str) -> Any:
    """Substitute the game default when a category does not store a setting."""
    value = getattr(item, name)
    if isinstance(item, Sound) and (name, value) not in _DEFAULTS.items():
        unplayed = _unplayed(archive, item)
        if name in unplayed:
            return _DEFAULTS[name]

    return value


def unstored_settings(archive: "SoundArchive") -> Iterator[tuple[object, str]]:
    return iter(problems(archive))


def dropped_settings(archive: "SoundArchive") -> Iterator[tuple[object, str]]:
    layout = layout_of(archive)
    found = categories_of(archive)
    if layout is None or found is None:
        return

    for category, sounds in found.sounds.items():
        for index, sound in enumerate(sounds):
            for name in _unplayed(archive, sound):
                if getattr(sound, name) != _DEFAULTS[name]:
                    setting = name.replace("_", " ")
                    yield sound, f"has a {setting} that its category doesn't store"

            made_up = _made_up_name(sound, category, index)
            if made_up is not None and sound.name != made_up:
                yield sound, f"cannot store name {sound.name!r}. It reopens as {made_up!r}"


_DEFAULTS: dict[str, Any] = {"volume": FULL_VOLUME, "pitch": 1.0}


def _unplayed(archive: "SoundArchive", sound: Sound) -> list[str]:
    layout = layout_of(archive)
    placed = place_of(archive, sound)
    if layout is None or placed is None:
        return []

    info_format = format_of(layout.table, placed.category)
    unplayed = [] if info_format & FORMAT_VOLUME else ["volume"]
    if isinstance(sound, StreamSound) and not info_format & FORMAT_PITCH:
        unplayed.append("pitch")

    return unplayed


def _made_up_name(sound: Sound, category: int, index: int) -> str | None:
    if category < sound_table.SE_CATEGORY_COUNT:
        return EFFECT_NAME.format(category, index)

    path = sound.file.external_path if sound.file is not None else None
    if category == sound_table.STREAM_CATEGORY and path is not None:
        return PurePosixPath(path).stem

    return None


def ignored_settings(archive: "SoundArchive") -> Iterator[tuple[object, str]]:
    return iter(())


def retarget(archive: "SoundArchive", old: Version, new: Version) -> None:
    if new != old:
        raise UnsupportedError(f"cannot retarget JAudio1 to version {str(new)!r}, expected {str(old)!r}")
