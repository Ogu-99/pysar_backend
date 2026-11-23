"""Find JAudio1 event sound tables in a game executable.

Queries inspect extracted DOL files and nearby disc images. Known addresses are tried before searching data sections.
The discovered tables are cached by archive directory. Event names resolve their sound IDs against the current model.
"""

import weakref
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from pysar_core.errors import FormatError
from pysar_core.filesystem import is_system_file
from pysar_core.formats import dol
from pysar_core.formats.jaudio import sound_table
from pysar_core.model.items import Sound
from pysar_core.model.jaudio1.ids import categories_of, place_of
from pysar_core.model.jaudio_game.profiles import EventTables, game_profile
from pysar_core.platform import Family

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

# Executable paths are relative to AudioRes's parent. Disc-image folders are relative to AudioRes.
DOL_PLACES = ("sys/main.dol", "../sys/main.dol", "main.dol", "&&systemdata/Start.dol")
IMAGE_FOLDERS = ("..", "../..")
_Tables = tuple[tuple[int, ...], tuple[int, ...]]


@dataclass(frozen=True, slots=True)
class EventSounds:
    effects: tuple[int, ...]
    music: tuple[int, ...]
    source: str


@dataclass(slots=True)
class _Kept:
    folder: Path | None
    found: EventSounds | None
    # Keys are game sound IDs. Labels must follow numbering changes in the editable archive.
    names: dict[int, list[str]] = field(default_factory=dict)


_kept: "weakref.WeakKeyDictionary[SoundArchive, _Kept]" = weakref.WeakKeyDictionary()


def event_sounds(archive: "SoundArchive") -> EventSounds | None:
    """Return discovered executable tables or None when no plausible tables were found."""
    return _record(archive).found


def _record(archive: "SoundArchive") -> _Kept:
    directory = archive.directory
    folder = None if directory is None else directory.absolute()
    kept = _kept.get(archive)
    if kept is not None and kept.folder == folder:
        return kept

    found = None
    profile = game_profile(archive) if archive.family is Family.JAUDIO1 else None
    tables = None if profile is None else profile.event_tables
    if tables is not None and folder is not None:
        found = _read_tables(archive, folder, tables)

    # Save-as destinations may omit the original executable or disc image.
    if found is None and kept is not None:
        found = kept.found

    kept = _Kept(folder, found)
    _kept[archive] = kept
    return kept


def find_dol(folder: Path) -> Iterator[tuple[str, str | None, bytes]]:
    """Search nearby extracted files before disc images. Unreadable candidates are skipped.

    Args:
        folder: The AudioRes directory.

    Yields:
        Source path with disc ID and executable bytes. Extracted files have no disc ID.
    """
    above = folder.parent
    for place in DOL_PLACES:
        path = above / place
        if path.is_file():
            try:
                yield str(path), None, path.read_bytes()
            except OSError:
                continue

    for relative in IMAGE_FOLDERS:
        images = folder / relative
        try:
            candidates = sorted(images.iterdir())
        except OSError:
            continue

        for path in candidates:
            if path.suffix.casefold() in dol.DISC_SUFFIXES and not is_system_file(path.name) and path.is_file():
                found = dol.read_disc_dol(path)
                if found is not None:
                    yield str(path.resolve()), found[0], found[1]


def _read_tables(archive: "SoundArchive", folder: Path, tables: EventTables) -> EventSounds | None:
    for source, game_id, data in find_dol(folder):
        try:
            code = dol.read(data)
        except FormatError:
            continue

        found = None
        if game_id is None or game_id in tables.game_ids:
            found = _at(code, tables)

        if found is None or not _plausible(archive, *found):
            found = _search(archive, code, tables)

        if found is not None:
            return EventSounds(found[0], found[1], source)

    return None


def _at(code: dol.Dol, tables: EventTables) -> _Tables | None:
    effects = code.words(*tables.effects)
    music = code.words(*tables.music)
    return None if effects is None or music is None else (effects, music)


def _search(archive: "SoundArchive", code: dol.Dol, tables: EventTables) -> _Tables | None:
    effects, music = tables.effects[1], tables.music[1]
    for _, words in code.data_words():
        for start in range(len(words) - effects - music + 1):
            if not _is_sequence(archive, words[start + effects]):
                continue

            found = (words[start : start + effects], words[start + effects : start + effects + music])
            if _plausible(archive, *found):
                return found

    return None


def _plausible(archive: "SoundArchive", effects: tuple[int, ...], music: tuple[int, ...]) -> bool:
    return all(_is_effect(archive, value) for value in effects) and all(_is_sequence(archive, value) for value in music)


def _sound_at(archive: "SoundArchive", sound_id: int) -> Sound | None:
    try:
        _, category, index = sound_table.split_sound_id(sound_id)
    except ValueError:
        return None

    categories = categories_of(archive)
    sounds = [] if categories is None else categories.sounds.get(category, [])
    return sounds[index] if 0 <= index < len(sounds) else None


def _is_effect(archive: "SoundArchive", value: int) -> bool:
    kind = value >> sound_table.TYPE_SHIFT
    return kind == sound_table.TYPE_SE and _sound_at(archive, value) is not None


def _is_sequence(archive: "SoundArchive", value: int) -> bool:
    kind = value >> sound_table.TYPE_SHIFT
    return kind == sound_table.TYPE_SEQUENCE and _sound_at(archive, value) is not None


def event_names(archive: "SoundArchive", sound: Sound) -> list[str]:
    """Resolve event labels using the sound's current ID. The returned list is independent of the cache."""
    kept = _record(archive)
    found = kept.found
    place = place_of(archive, sound)
    if found is None or place is None:
        return []

    if not kept.names:
        for prefix, values in (("SE", found.effects), ("BGM", found.music)):
            for number, value in enumerate(values):
                kept.names.setdefault(value, []).append(f"{prefix} {number}")

    return list(kept.names.get(place.value, ()))
