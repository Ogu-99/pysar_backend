"""Choose and fit target players for pasted sounds.

suggested_player() prefers matching names and playback categories. Unmatched music needs a player. Voice sounds may
share an effects player. DS players are restricted by playback kind and JAudio must use existing table categories.

Suggestions use weakly held counts that expire after archive edits. Newly added players grow to meet playback needs.
Existing game players retain their settings and produce shortfall notes instead.
"""

import weakref
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from pysar_core.errors import ArgumentError
from pysar_core.model import SoundArchive
from pysar_core.model.archive import FIRST_NAME_NUMBER
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.edit_checks import contains
from pysar_core.model.history import History
from pysar_core.model.indexes import NAMED_LISTS
from pysar_core.model.items import Player, Sound, StreamSound
from pysar_core.model.players import (
    STREAM_PLAYER_CHANNELS,
    STREAM_PLAYER_NAME,
    PlayerNeeds,
    add_player,
    fit,
    needs,
    player_plays,
    shortfalls,
)
from pysar_core.pasting.categories import Category, categories_of, name_category, sound_category, words
from pysar_core.pasting.jaudio_targets import fitting_players, is_jaudio
from pysar_core.platform import Family

NEW_PLAYER_NAMES = {Category.MUSIC: "PLAYER_BGM", Category.VOICE: "PLAYER_VOICE", Category.EFFECTS: "PLAYER_SE"}
NEW_PLAYER_NAME = "PLAYER"


GENERIC_PLAYER_WORDS = frozenset({"PLAYER", "STRM"})


CONTROL_WORDS = frozenset({"CONTROL", "CTRL", "TRACK", "TRG", "TRIGGER", "SYNC", "PAUSE", "DUMMY"})


@dataclass(eq=False, slots=True)
class _Tallies:
    """Player usage counts for one archive revision.

    The history is weakly referenced because an edit of the archive's own
    settings keeps the archive in its history.
    """

    history: "weakref.ref[History]"
    revision: int
    categories: dict[int, Category]
    played: Counter[tuple[int, type[Sound], Category | None]]
    of_category: Counter[tuple[int, Category]]
    of_kind: dict[type[Sound], Counter[int]]
    words: dict[int, frozenset[str]]


_TALLIES: "weakref.WeakKeyDictionary[SoundArchive, _Tallies]" = weakref.WeakKeyDictionary()


def suggested_player(target: SoundArchive, sound: Sound, *, kind: type[Sound] | None = None) -> Player | None:
    """Suggest a compatible target player or return None when a new one is needed."""
    (player,) = suggested_players(target, [sound], kinds=[kind])
    return player


def suggested_players(
    target: SoundArchive, sounds: Sequence[Sound], *, kinds: Sequence[type[Sound] | None] | None = None
) -> list[Player | None]:
    """Suggest one target player per source sound using shared usage counts.

    Args:
        kinds: One target kind per sound. None entries keep their sound's kind.
    """
    chosen = [None] * len(sounds) if kinds is None else list(kinds)
    if len(chosen) != len(sounds):
        raise ArgumentError(f"expected {len(sounds)} paste kinds, got {len(chosen)}")

    tallies = _tallied(target)
    return [_suggested(target, tallies, sound, kind) for sound, kind in zip(sounds, chosen, strict=True)]


def new_player_name(target: SoundArchive, sound: Sound, *, kind: type[Sound] | None = None) -> str:
    """Choose an unused player name from the source player or sound category.

    Generated DS player names do not count as meaningful source names. DS stream players use the stream-player prefix.
    """
    kind = type(sound) if kind is None else kind
    like = _like(target, sound, kind)
    own = like.name if like is not None else None
    if own is None or set(words(own)) <= GENERIC_PLAYER_WORDS | _digits(own):
        category = sound_category(sound)
        own = NEW_PLAYER_NAME if category is None else NEW_PLAYER_NAMES[category]
        if _plays_streams(target, kind):
            own = STREAM_PLAYER_NAME

    return _free_name(target, own)


def player_for(target: SoundArchive, sound: Sound, kind: type[Sound], given: Player | None) -> Player:
    """Resolve a target player and create or adapt an added player when needed.

    The caller must already hold a target history edit. JAudio categories cannot be created.
    """
    if given is not None and not contains(target.players, given):
        raise ArgumentError(f"player {given.name!r} does not belong to the target archive")

    if is_jaudio(target):
        return _category_for(target, sound, kind, given)

    chosen = given if given is not None else suggested_player(target, sound, kind=kind)
    if chosen is None:
        name = new_player_name(target, sound, kind=kind)
        chosen = add_player(target, name, like=sound.player, kind=kind)

    playing = any(each.player is chosen for each in target.sounds)
    if player_plays(target, chosen, kind) or playing:
        return chosen

    if target.provenance.added(chosen):
        streams = STREAM_PLAYER_CHANNELS if _plays_streams(target, kind) else None
        fit(target, chosen, PlayerNeeds(stream_channels=streams))

    return chosen


def _category_for(target: SoundArchive, sound: Sound, kind: type[Sound], given: Player | None) -> Player:
    fitting = fitting_players(target, kind)
    if given is not None and not contains(fitting, given):
        raise ArgumentError(f"player {given.name!r} cannot accept pasted {kind.__name__} sounds")

    chosen = given if given is not None else suggested_player(target, sound, kind=kind)
    if chosen is None:
        named = target.family.display_name
        raise ArgumentError(f"no {named} category accepts {kind.__name__} sound {sound.name!r}")

    return chosen


def fitted(target: SoundArchive, sound: Sound) -> list[str]:
    """Fit an added player to a pasted sound or report an existing player's shortfalls."""
    player = sound.player

    if player is None or is_jaudio(target):
        return []

    needed = needs(target, sound)
    if target.provenance.added(player):
        fit(target, player, needed)
        return []

    return shortfalls(player, sound, needed)


def _suggested(target: SoundArchive, tallies: _Tallies, sound: Sound, kind: type[Sound] | None) -> Player | None:
    kind = type(sound) if kind is None else kind
    players = [each for each in target.players if player_plays(target, each, kind)]
    jaudio = is_jaudio(target)
    if jaudio:
        players = fitting_players(target, kind)

    own = sound.player.name if sound.player is not None else None
    same = next((each for each in players if own and each.name == own), None)
    if same is not None or not players:
        return same

    category = sound_category(sound)
    told = any(id(each) in tallies.categories for each in players)
    if category is None or not told or _plays_streams(target, kind):
        return _playing_most(tallies, players, kind)

    named = {*words(sound.name or ""), *words(own or "")}
    fitting = _of_category(tallies, players, category, named)
    if not fitting and category is Category.VOICE:
        fitting = _of_category(tallies, players, Category.EFFECTS, named)

    if not fitting:
        return _playing_most(tallies, players, kind) if jaudio else None

    return max(
        fitting,
        key=lambda each: (
            len(named & tallies.words.get(id(each), frozenset())),
            tallies.of_category[(id(each), category)],
            tallies.played[(id(each), kind, category)],
        ),
    )


def _of_category(tallies: _Tallies, players: list[Player], category: Category, named: set[str]) -> list[Player]:
    found = [each for each in players if tallies.categories.get(id(each)) is category]
    usual = []
    for each in found:
        purposes = tallies.words.get(id(each), frozenset()) & CONTROL_WORDS
        if not purposes or purposes & named:
            usual.append(each)

    return usual or found


def _playing_most(tallies: _Tallies, players: list[Player], kind: type[Sound]) -> Player:
    listed = {id(each): each for each in players}
    for most, _ in tallies.of_kind.get(kind, Counter()).most_common():
        if most in listed:
            return listed[most]

    return players[0]


def _tallied(archive: SoundArchive) -> _Tallies:
    history = archive.history
    kept = _TALLIES.get(archive)
    if kept is not None and not history.editing and _describes(kept, history):
        return kept

    tallies = _counted(archive)
    if not history.editing:
        _TALLIES[archive] = tallies

    return tallies


def _describes(tallies: _Tallies, history: History) -> bool:
    return tallies.history() is history and tallies.revision == history.revision


def _counted(archive: SoundArchive) -> _Tallies:
    played: Counter[tuple[int, type[Sound], Category | None]] = Counter()
    for sound in archive.sounds:
        if sound.player is not None:
            played[(id(sound.player), type(sound), name_category(sound.name))] += 1

    of_category: Counter[tuple[int, Category]] = Counter()
    of_kind: dict[type[Sound], Counter[int]] = {}
    by_player: dict[int, Counter[Category]] = {}
    for (player, kind, category), count in played.items():
        of_kind.setdefault(kind, Counter())[player] += count
        if category is not None:
            of_category[(player, category)] += count
            by_player.setdefault(player, Counter())[category] += count

    players = archive.players
    return _Tallies(
        history=weakref.ref(archive.history),
        revision=archive.history.revision,
        categories=categories_of(players, by_player),
        played=played,
        of_category=of_category,
        of_kind=of_kind,
        words={id(each): frozenset(words(each.name or "")) for each in players},
    )


def _like(target: SoundArchive, sound: Sound, kind: type[Sound]) -> Player | None:
    like = sound.player
    if like is None or target.family is not Family.NITRO:
        return like

    return like if (like.stream_channels is not None) == _streams(kind) else None


def _free_name(target: SoundArchive, name: str) -> str:
    shared = capabilities_of(target).shared_namespace
    lists = NAMED_LISTS if shared else ("players",)

    def taken(candidate: str) -> bool:
        return any(target.named_in(each, candidate) is not None for each in lists)

    free, number = name, FIRST_NAME_NUMBER
    while taken(free):
        free = f"{name}_{number}"
        number += 1

    return free


def _plays_streams(archive: SoundArchive, kind: type[Sound]) -> bool:
    return archive.family is Family.NITRO and _streams(kind)


def _streams(kind: type[Sound]) -> bool:
    return issubclass(kind, StreamSound)


def _digits(name: str) -> set[str]:
    return {word for word in words(name) if word.isdigit()}
