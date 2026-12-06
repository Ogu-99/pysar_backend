"""Allocate players and determine the memory and channels a sound needs.

needs() accounts for files not already loaded by groups. Wii player heaps hold sequence data only. Other families also
load banks and wave data into player heaps. Heap blocks include the Nitro allocator header and alignment padding.

DS stream players reserve hardware channels. Sequence players use a channel mask where zero permits all channels.
PSG and noise instruments need their dedicated channels. fit() grows a player's settings and shortfalls() explains gaps.

Group and bank analysis is cached at committed history revisions. Pending edits bypass the cache. Direct attribute
assignments outside the history API do not invalidate it.
"""

import weakref
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from pysar_core.binary import align_up
from pysar_core.errors import EditError, PysarCoreError
from pysar_core.formats import FileKind
from pysar_core.formats.nitro import sbnk
from pysar_core.model.families import stores
from pysar_core.model.group_loads import group_files, needed_files
from pysar_core.model.history import History
from pysar_core.model.items import ALL_CHANNELS, Bank, GroupFile, Player, SequenceSound, Sound, StreamSound, describe
from pysar_core.model.limits import ONE_SOUND
from pysar_core.model.nitro.memory import HEAP_ALIGNMENT, HEAP_BLOCK_HEADER
from pysar_core.model.nitro.storing import CHANNELS
from pysar_core.platform import Family

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


SETTINGS = ("playable_sound_count", "heap_size", "channel_flags", "stream_channels")


# Mario & Luigi stream players reserve two channels even for a new mono stream.
STREAM_PLAYER_CHANNELS = 2
STREAM_PLAYER_NAME = "PLAYER_STRM"

PSG_CHANNELS = 0x3F00
NOISE_CHANNELS = 0xC000

HARDWARE = {PSG_CHANNELS: "the PSG's", NOISE_CHANNELS: "the noise's"}

INSTRUMENT_CHANNELS = {sbnk.INST_PSG: PSG_CHANNELS, sbnk.INST_NOISE: NOISE_CHANNELS}


@dataclass(frozen=True, slots=True)
class PlayerNeeds:
    """Resource requirements for one playing sound.

    Attributes:
        heap_size: Bytes needed for file allocations not supplied by groups.
        channel_count: Minimum number of DS hardware channels available to a sequence.
        channel_masks: Each mask requires at least one of its channels.
        stream_channels: DS stream channel count. None identifies a sequence player.
    """

    heap_size: int = 0

    channel_count: int = 0
    channel_masks: tuple[int, ...] = ()

    stream_channels: int | None = None


@dataclass(eq=False, slots=True)
class _PlayerAnalysis:
    # An edit of the archive's own settings keeps the archive in its history.
    # A strong reference here would defeat the weak cache key.
    history: "weakref.ref[History]"
    revision: int

    loaded: dict[int, GroupFile]

    masks: dict[int, tuple[Bank, tuple[int, ...]]] = field(default_factory=dict)


_analyses: "weakref.WeakKeyDictionary[SoundArchive, _PlayerAnalysis]" = weakref.WeakKeyDictionary()


def add_player(
    archive: "SoundArchive",
    name: str | None,
    *,
    like: Player | None = None,
    kind: type[Sound] | None = None,
    index: int | None = None,
) -> Player:
    """Add a player with supported settings copied from another player.

    Args:
        like: May belong to another archive or platform. None uses default settings.
        kind: On DS this selects the stream-player or sequence-player settings.
        index: Insertion position. None appends the player.
    """
    player = Player(name, **settings_like(archive, like, kind))
    archive.add(player, index)
    return player


def settings_like(archive: "SoundArchive", like: Player | None, kind: type[Sound] | None = None) -> dict[str, Any]:
    """Copy settings supported by the destination and reserve capacity for at least one sound.

    A DS stream player receives free hardware channels when the source player cannot supply stream settings.
    """
    if archive.family is Family.NITRO and kind is not None:
        streams = issubclass(kind, StreamSound)
        if like is not None and (like.stream_channels is not None) != streams:
            like = None

        if streams and like is None:
            channels = free_stream_channels(archive, STREAM_PLAYER_CHANNELS)
            return {**_stream_player_settings(), "stream_channels": channels}

    settings: dict[str, Any] = {}
    if like is None:
        return settings

    for name in SETTINGS:
        if stores(archive, Player, name):
            value = getattr(like, name)
            settings[name] = list(value) if isinstance(value, list) else value

    count = settings.get("playable_sound_count", ONE_SOUND)
    settings["playable_sound_count"] = max(count, ONE_SOUND)
    return settings


def fitting_player(
    archive: "SoundArchive", kind: type[Sound], player: Player | None, channel_count: int = 1
) -> Player | None:
    """Reuse a suitable player or allocate a DS stream player with enough channels.

    Other families retain the supplied player. Allocation joins the caller's active history edit.
    """
    if archive.family is not Family.NITRO:
        return player

    if issubclass(kind, StreamSound):
        if not 1 <= channel_count <= CHANNELS:
            raise EditError(
                f"cannot allocate DS stream channels: count must be in 1..{CHANNELS!r}, got {channel_count!r}"
            )
        return _stream_player(archive, player, channel_count)

    if player is None or player.stream_channels is None:
        return player

    players = archive.players
    return next((each for each in players if each.stream_channels is None), player)


def _stream_player(archive: "SoundArchive", player: Player | None, channel_count: int) -> Player:
    def fits(candidate: Player) -> bool:
        channels = candidate.stream_channels
        return channels is not None and len(channels) >= channel_count

    if player is not None and fits(player):
        return player

    for candidate in archive.players:
        if fits(candidate):
            return candidate

    count = max(channel_count, STREAM_PLAYER_CHANNELS)
    player = Player(None, stream_channels=free_stream_channels(archive, count))
    if not archive.names_left_out:
        player.name = archive.free_name(player, STREAM_PLAYER_NAME)

    archive.add(player)
    return player


def player_plays(archive: "SoundArchive", player: Player, kind: type[Sound]) -> bool:
    """Check the DS distinction between stream and sequence players. Other families accept either kind."""
    if archive.family is not Family.NITRO:
        return True

    return (player.stream_channels is not None) == issubclass(kind, StreamSound)


def needs(archive: "SoundArchive", sound: Sound) -> PlayerNeeds:
    """Calculate file memory and DS hardware requirements at the current history state."""
    kept = _analysis_for(archive)
    heap = sum(_block(file.size) for file in _heap_files(archive, sound, kept))
    if archive.family is not Family.NITRO:
        return PlayerNeeds(heap)

    if isinstance(sound, StreamSound):
        return PlayerNeeds(heap, stream_channels=max(sound.channel_count, 1))

    if isinstance(sound, SequenceSound):
        tracks = min(max(sound.track_flags.bit_count(), 1), CHANNELS)
        return PlayerNeeds(heap, tracks, _channel_masks(sound, kept))

    return PlayerNeeds(heap)


def heap_files(archive: "SoundArchive", sound: Sound) -> list[GroupFile]:
    """Return files that must enter the player's heap because no archive group loads them."""
    return _heap_files(archive, sound, _analysis_for(archive))


def _heap_files(archive: "SoundArchive", sound: Sound, kept: _PlayerAnalysis) -> list[GroupFile]:
    loaded = kept.loaded
    files = [file for file in needed_files(archive, sound) if id(file) not in loaded]
    if archive.family is Family.NW4R:
        played = sound.file if isinstance(sound, SequenceSound) else None
        return [file for file in files if file is played]

    return files


def _analysis_for(archive: "SoundArchive") -> _PlayerAnalysis:
    history = archive.history
    kept = _analyses.get(archive)
    if kept is not None and not history.editing and _describes(kept, history):
        return kept

    loaded = {id(file): file for group in archive.groups for file in group_files(archive, group)}
    kept = _PlayerAnalysis(weakref.ref(history), history.revision, loaded)
    if not history.editing:
        _analyses[archive] = kept

    return kept


def _describes(kept: _PlayerAnalysis, history: History) -> bool:
    return kept.history() is history and kept.revision == history.revision


def _block(size: int) -> int:
    return HEAP_BLOCK_HEADER + align_up(size, HEAP_ALIGNMENT)


def _channel_masks(sound: SequenceSound, kept: _PlayerAnalysis) -> tuple[int, ...]:
    masks: set[int] = set()
    for bank in sound.banks:
        if bank is not None:
            masks.update(_bank_masks(bank, kept))

    return tuple(sorted(masks))


def _bank_masks(bank: Bank, kept: _PlayerAnalysis) -> tuple[int, ...]:
    found = kept.masks.get(id(bank))
    if found is not None and found[0] is bank:
        return found[1]

    kinds = _instrument_kinds(bank) & INSTRUMENT_CHANNELS.keys()
    masks = tuple(sorted({INSTRUMENT_CHANNELS[kind] for kind in kinds}))
    kept.masks[id(bank)] = bank, masks
    return masks


def _instrument_kinds(bank: Bank | None) -> set[int]:
    file = bank.file if bank is not None else None
    if file is None or file.kind is not FileKind.BANK:
        return set()

    try:
        read = sbnk.read(file.data)
    except PysarCoreError:
        return set()

    kinds: set[int] = set()
    for instrument in read.instruments:
        if isinstance(instrument, sbnk.SNDInstData):
            kinds.add(instrument.type)
        elif instrument is not None:
            kinds.update(each.type for each in instrument.inst_offset)

    return kinds


def fit(archive: "SoundArchive", player: Player, needed: PlayerNeeds) -> None:
    """Grow a player's settings in one edit. DS players may change between stream and sequence roles."""
    changes: dict[str, Any] = {}
    if player.playable_sound_count < ONE_SOUND:
        changes["playable_sound_count"] = ONE_SOUND

    count = needed.stream_channels
    if count is not None:
        channels = player.stream_channels
        if channels is None or len(channels) < count:
            wanted = max(count, STREAM_PLAYER_CHANNELS)
            channels = free_stream_channels(archive, wanted, besides=player)
            changes = {**_stream_player_settings(), "stream_channels": channels}
    else:
        if player.stream_channels is not None:
            changes["stream_channels"] = None

        if player.heap_size < needed.heap_size:
            changes["heap_size"] = needed.heap_size

        mask = fitting_mask(archive, player.channel_flags, needed)
        if mask != player.channel_flags:
            changes["channel_flags"] = mask

    if changes:
        archive.set(player, **changes)


def fitting_mask(archive: "SoundArchive", mask: int, needed: PlayerNeeds) -> int:
    """Add required DS channels while preserving an already sufficient mask.

    Prefer the lowest channels that stream players have not reserved. Reserved channels remain a last resort.
    """
    allowed = mask or ALL_CHANNELS
    if not _lacks(allowed, needed):
        return mask

    streamed = {channel for each in archive.players for channel in each.stream_channels or ()}
    order = [channel for channel in range(CHANNELS) if channel not in streamed]
    order += [channel for channel in range(CHANNELS) if channel in streamed]
    for kind in needed.channel_masks:
        if not allowed & kind:
            allowed |= 1 << next(each for each in order if 1 << each & kind)

    for channel in order:
        if allowed.bit_count() >= needed.channel_count:
            break

        allowed |= 1 << channel

    return allowed


def free_stream_channels(archive: "SoundArchive", count: int, *, besides: Player | None = None) -> list[int]:
    """Choose DS channels from highest to lowest.

    Prefer channels unused by other stream players. Reuse reserved channels only when necessary.
    """
    if not 0 <= count <= CHANNELS:
        raise EditError(f"cannot allocate DS channels: count must be in 0..{CHANNELS!r}, got {count!r}")

    taken = {channel for each in archive.players if each is not besides for channel in each.stream_channels or ()}
    highest = list(reversed(range(CHANNELS)))
    free = [channel for channel in highest if channel not in taken]
    return [*free, *(channel for channel in highest if channel in taken)][:count]


def shortfalls(player: Player, sound: Sound, needed: PlayerNeeds) -> list[str]:
    """Describe missing heap space and sequence channels. Stream-player compatibility is checked separately."""
    if needed.stream_channels is not None or player.stream_channels is not None:
        return []

    notes: list[str] = []
    named, played = describe(player), describe(sound)
    if player.heap_size < needed.heap_size:
        notes.append(
            f"no group loads the files of {played}. {named} has {player.heap_size!r} heap bytes"
            f" but needs {needed.heap_size!r}"
        )

    allowed = player.channel_flags or ALL_CHANNELS
    if allowed.bit_count() < needed.channel_count:
        notes.append(
            f"cannot play {played}: it needs {needed.channel_count!r} sequence channels"
            f" but {named} allows {allowed.bit_count()!r}"
        )

    notes.extend(
        f"cannot play instruments of {played}: {named} allows none of {HARDWARE[kind]} channels"
        for kind in needed.channel_masks
        if not allowed & kind
    )

    return notes


def _lacks(allowed: int, needed: PlayerNeeds) -> bool:
    missing = any(not allowed & kind for kind in needed.channel_masks)
    return missing or allowed.bit_count() < needed.channel_count


def _stream_player_settings() -> dict[str, Any]:
    fresh = Player(None)
    return {name: getattr(fresh, name) for name in SETTINGS if name != "stream_channels"}
