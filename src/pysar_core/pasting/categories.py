"""Infer music and voice or effects categories from item names.

name_category() recognizes whole words split at underscores and case or digit boundaries. sound_category() falls back to
the player's name. Unnamed player categories can be inferred from the sounds they play.
"""

import enum
import re
from collections import Counter
from collections.abc import Iterable, Mapping

from pysar_core.model import SoundArchive
from pysar_core.model.items import Player, Sound


class Category(enum.Enum):
    MUSIC = "music"
    VOICE = "voice"
    EFFECTS = "effects"


WORD_PATTERN = re.compile(r"[A-Z]+(?![a-z])|[A-Z][a-z]*|[a-z]+|[0-9]+")

CATEGORY_WORDS = {
    Category.MUSIC: frozenset({"BGM", "MUS", "MUSIC", "SONG", "SONGS", "JINGLE", "FANFARE"}),
    Category.VOICE: frozenset({"VOICE", "VOICES", "VO", "VOC", "VOX"}),
    Category.EFFECTS: frozenset({"SE", "SFX", "FX", "SYS", "SYSTEM", "SND", "EFFECT", "EFFECTS"}),
}

MUSIC_EFFECT = "ME"
KIND_WORDS = frozenset({"PLAYER", "STRM", "STREAM", "SEQ", "WSD", "WAVE"})

PRIORITY_CATEGORIES = (Category.MUSIC, Category.VOICE)


def words(name: str) -> list[str]:
    """Split a name at case and digit boundaries and return uppercase words."""
    return [word.upper() for word in WORD_PATTERN.findall(name)]


def name_category(name: str | None) -> Category | None:
    """Infer a category or return None when no category word appears.

    Music and voice labels take priority over effects. ME counts as music only before descriptive name words.
    """
    if name is None:
        return None

    found: list[Category] = []
    leading = True
    for word in words(name):
        if word == MUSIC_EFFECT and leading:
            found.append(Category.MUSIC)

        found += [category for category, named in CATEGORY_WORDS.items() if word in named]
        leading = leading and word in KIND_WORDS

    specific = [category for category in found if category in PRIORITY_CATEGORIES]
    if specific:
        return specific[0]

    return found[0] if found else None


def sound_category(sound: Sound) -> Category | None:
    category = name_category(sound.name)
    if category is None and sound.player is not None:
        category = name_category(sound.player.name)

    return category


def player_categories(archive: SoundArchive) -> dict[int, Category]:
    """Map player object IDs to categories inferred from names and sound usage.

    A tied usage count leaves an unnamed player's category unknown.
    """
    played: dict[int, Counter[Category]] = {}
    for sound in archive.sounds:
        category = name_category(sound.name)
        if sound.player is not None and category is not None:
            played.setdefault(id(sound.player), Counter())[category] += 1

    return categories_of(archive.players, played)


def categories_of(players: Iterable[Player], played: Mapping[int, Counter[Category]]) -> dict[int, Category]:
    """Combine player names with usage counts keyed by player object ID."""
    categories: dict[int, Category] = {}
    for player in players:
        category = name_category(player.name)
        if category is None:
            category = _most_of(played.get(id(player), Counter()))

        if category is not None:
            categories[id(player)] = category

    return categories


def _most_of(counts: Counter[Category]) -> Category | None:
    ranked = counts.most_common(2)
    if not ranked or (len(ranked) == 2 and ranked[0][1] == ranked[1][1]):
        return None

    return ranked[0][0]
