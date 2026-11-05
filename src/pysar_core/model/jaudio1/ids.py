"""Resolve JAudio1 sound categories and game sound IDs.

Category membership determines each sound's numeric ID. categories_of() caches assignments for a committed history
revision. Pending edits bypass the cache because category membership can change before the revision advances.
"""

import re
import weakref
from dataclasses import dataclass
from typing import TYPE_CHECKING, NamedTuple

from pysar_core.formats.jaudio import sound_table
from pysar_core.model.files import SoundFile
from pysar_core.model.items import SequenceSound, Sound, SoundSet, StreamSound
from pysar_core.model.jaudio1.layout import Layout, layout_of
from pysar_core.model.jaudio1.tables import EFFECT_SET, FORMAT_INDIRECT, SEQUENCE_SET, STREAM_SET, format_of, game_id

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive
    from pysar_core.model.history import History

_EFFECT_SET = re.compile(EFFECT_SET.replace("{}", r"(\d+)"))
_NAMED_CATEGORIES = {SEQUENCE_SET: sound_table.SEQUENCE_CATEGORY, STREAM_SET: sound_table.STREAM_CATEGORY}


@dataclass(frozen=True, slots=True)
class Placed:
    category: int
    index: int

    @property
    def value(self) -> int:
        return game_id(self.category, self.index)

    @property
    def is_effect(self) -> bool:
        return self.category < sound_table.SE_CATEGORY_COUNT


@dataclass(slots=True)
class Categories:
    sounds: dict[int, list[Sound]]
    places: dict[int, Placed]
    unplaced: list[Sound]

    def place_of(self, sound: Sound) -> Placed | None:
        return self.places.get(id(sound))

    def counts(self) -> list[int]:
        return [len(self.sounds.get(category, ())) for category in range(sound_table.SE_CATEGORY_COUNT)]


class _CachedCategories(NamedTuple):
    history: "weakref.ref[History]"
    revision: int
    categories: Categories


_category_cache: "weakref.WeakKeyDictionary[SoundArchive, _CachedCategories]" = weakref.WeakKeyDictionary()


def categories_of(archive: "SoundArchive") -> Categories | None:
    """Return category assignments for the current history state.

    Returns:
        Cached assignments outside an edit. None means the archive has no JAudio1 layout.
    """
    layout = layout_of(archive)
    if layout is None:
        return None

    history = archive.history
    kept = _category_cache.get(archive)
    current = kept is not None and kept.history() is history and not history.editing
    if current and kept is not None and kept.revision == history.revision:
        return kept.categories

    found = _categories(archive, layout)
    # Pending edits can change membership without advancing the history revision.
    if not history.editing:
        _category_cache[archive] = _CachedCategories(weakref.ref(history), history.revision, found)

    return found


def place_of(archive: "SoundArchive", sound: Sound) -> Placed | None:
    found = categories_of(archive)
    return None if found is None else found.place_of(sound)


def category_of(layout: Layout, sound_set: SoundSet) -> int | None:
    """Resolve a loaded category or a generated category-set name."""
    known = layout.categories.get(id(sound_set))
    if known is not None and known[0] is sound_set:
        return known[1]

    name = sound_set.name or ""
    named = _NAMED_CATEGORIES.get(name)
    if named is not None:
        return named

    match = _EFFECT_SET.fullmatch(name)
    category = None if match is None else int(match.group(1))
    if category is None or category >= sound_table.SE_CATEGORY_COUNT:
        return None

    return category


def _categories(archive: "SoundArchive", layout: Layout) -> Categories:
    sounds: dict[int, list[Sound]] = {}
    places: dict[int, Placed] = {}
    in_archive = {id(sound) for sound in archive.sounds}
    for sound_set in archive.sound_sets:
        category = category_of(layout, sound_set)
        if category is None:
            continue

        members = sounds.setdefault(category, [])
        for sound in sound_set.sounds:
            if id(sound) in in_archive and id(sound) not in places:
                places[id(sound)] = Placed(category, len(members))
                members.append(sound)

    engine = engine_file(layout)
    unplaced = []
    for sound in archive.sounds:
        if id(sound) in places:
            continue

        category = _kind_category(sound, engine)
        if category is None:
            unplaced.append(sound)
            continue

        members = sounds.setdefault(category, [])
        places[id(sound)] = Placed(category, len(members))
        members.append(sound)

    return Categories(sounds, places, unplaced)


def _kind_category(sound: Sound, engine: SoundFile | None) -> int | None:
    if isinstance(sound, StreamSound):
        return sound_table.STREAM_CATEGORY

    if isinstance(sound, SequenceSound) and sound.file is not engine:
        return sound_table.SEQUENCE_CATEGORY

    return None


def engine_number(layout: Layout) -> int:
    return sequence_number(layout, layout.game.se_engine)


def named_engine(layout: Layout) -> int | None:
    game = layout.game
    if game.se_engine_file is None or layout.sequence_index is not None:
        return None

    return game.se_engine


def sequence_number(layout: Layout, index: int) -> int:
    table = layout.table
    records = table.category(sound_table.SEQUENCE_CATEGORY)
    indirect = format_of(table, sound_table.SEQUENCE_CATEGORY) & FORMAT_INDIRECT
    if indirect and 0 <= index < len(records):
        return records[index].offset_no

    return index


def engine_file(layout: Layout) -> SoundFile | None:
    """Resolve the engine through the BARC alias table or the game profile."""
    if layout.engine is not None:
        return layout.engine

    number = engine_number(layout)
    index = layout.sequence_index
    if index is not None:
        if not 0 <= number < len(index.entries):
            return None

        number = index.real_index(number)

    return layout.sequence_files.get(number)
