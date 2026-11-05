"""Check whether editable items can be represented by Nitro tables.

unstorable() yields item-specific diagnostics for saving and validation. It checks Nitro channel limits and sequence
entry constraints. General file validation reports malformed bytes separately from these model-level constraints.
"""

import struct
from collections.abc import Iterator
from typing import TYPE_CHECKING

from pysar_core.errors import PysarCoreError
from pysar_core.formats import FileKind
from pysar_core.formats.nitro.ssar import Ssar
from pysar_core.formats.nitro.sseq import Sseq
from pysar_core.model.files import Peeked, SoundFile
from pysar_core.model.items import ALL_CHANNELS, Bank, Group, Player, SequenceSound, Sound, SoundSet, StreamSound
from pysar_core.model.nitro.groups import kind_of
from pysar_core.model.nitro.sequences import UNSTORED_START, archive_file, stored_start
from pysar_core.model.nitro.tables import Tables
from pysar_core.model.wave_archive_numbers import bank_slots

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

MAX_BANK = 0xFFFF
MAX_PLAYER = 0xFF
CHANNELS = 16
WAVE_ARCHIVE_SLOTS = 4

_STREAM_PLAYER_DEFAULTS = Player(None)


_DATA_ERRORS = (PysarCoreError, ValueError, TypeError, IndexError, struct.error)

Problem = tuple[object, str]


def unstorable(archive: "SoundArchive") -> Iterator[Problem]:
    """Yield representability problems without modifying the archive."""
    tables = Tables(archive)
    peeked = Peeked()
    for sound in archive.sounds:
        yield from _sound(sound, tables, peeked)

    for sound_set in archive.sound_sets:
        yield from _sound_set(sound_set, tables)

    for bank in archive.banks:
        yield from _bank(bank)

    for player in archive.players:
        yield from _player(player)

    for group in archive.groups:
        yield from _group(group, tables)

    for wave_archive in archive.wave_archives:
        if wave_archive.is_empty:
            yield wave_archive, "has no data for its embedded DS wave archive"


def _sound(sound: Sound, tables: Tables, peeked: Peeked) -> Iterator[Problem]:
    if isinstance(sound, SequenceSound):
        yield from _sequence_sound(sound, tables, peeked)
    elif isinstance(sound, StreamSound):
        player = sound.player
        if player is not None and player.stream_channels is None:
            yield sound, f"uses player of sequences {player.name!r} for a stream"
        elif player is not None and _too_high(tables, player, MAX_PLAYER):
            yield (sound, (f"uses stream player number {tables.number(player)!r}, expected 0..{MAX_PLAYER}"))
    else:
        yield sound, f"has unsupported DS sound kind {type(sound).__name__!r}"


def _sequence_sound(sound: SequenceSound, tables: Tables, peeked: Peeked) -> Iterator[Problem]:
    player = sound.player
    if player is not None and player.stream_channels is not None:
        yield sound, f"uses player of streams {player.name!r} for a sequence"
    elif player is not None and _too_high(tables, player, MAX_PLAYER):
        yield (sound, f"uses player number {tables.number(player)!r}, expected 0..{MAX_PLAYER}")

    banks = [bank for bank in sound.banks if bank is not None]
    if banks and _too_high(tables, banks[0], MAX_BANK):
        yield (sound, f"uses bank number {tables.number(banks[0])!r}, expected 0..{MAX_BANK}")

    file = sound.file
    if not isinstance(file, SoundFile) or file.is_empty or file.is_external:
        return

    sound_set = tables.set_of(sound)
    if file.kind is FileKind.SEQUENCE_ARCHIVE and sound_set is None:
        yield sound, "plays a sequence archive but isn't in the set that owns it"
        return

    if file.kind is FileKind.SEQUENCE and sound_set is not None:
        yield sound, "plays a sequence file but belongs to a sequence-archive set"
        return

    contents = _peek(file, peeked)
    start = sound.start_offset
    if isinstance(contents, Sseq | Ssar):
        stored = stored_start(contents.sequence_data, start, sound.track_flags)
        if stored is None:
            yield (sound, f"{UNSTORED_START} (offset {start!r}, tracks {sound.track_flags!r})")
        elif isinstance(contents, Sseq) and stored != 0:
            yield sound, f"starts at offset {stored!r}, but a sequence file starts at 0"


def _sound_set(sound_set: SoundSet, tables: Tables) -> Iterator[Problem]:
    if any(not isinstance(each, SequenceSound) for each in sound_set.sounds):
        yield sound_set, "covers sounds other than sequence sounds"
        return

    file = archive_file(sound_set)
    if file is None and sound_set.sounds:
        yield sound_set, "covers sounds that play different files"
    elif sound_set.sounds and sound_set.file is not None:
        yield sound_set, "has both sounds and an explicit file: only empty sets can own a file directly"
    elif file is not None and not file.is_empty and file.kind is not FileKind.SEQUENCE_ARCHIVE:
        kind = file.kind
        yield sound_set, f"uses file kind {None if kind is None else kind.name!r}, expected a sequence archive"

    others = [
        each
        for each in tables.archive.sound_sets
        if each is not sound_set and file is not None and archive_file(each) is file
    ]
    if others:
        yield sound_set, "shares its sequence archive with another set"


def _bank(bank: Bank) -> Iterator[Problem]:
    slots = bank_slots(bank)
    if len(slots) != len(bank.wave_archives):
        yield (bank, f"has {len(bank.wave_archives)!r} wave archives but {len(slots)!r} slots")
    elif any(not 0 <= slot < WAVE_ARCHIVE_SLOTS for slot in slots):
        yield (bank, (f"uses slots of wave archives outside 0..{WAVE_ARCHIVE_SLOTS - 1}: {slots!r}"))
    elif len(set(slots)) != len(slots):
        yield bank, f"puts two wave archives into one slot: {slots!r}"


def _player(player: Player) -> Iterator[Problem]:
    if player.stream_channels is None:
        if not 0 <= player.channel_flags <= ALL_CHANNELS:
            yield (player, f"has channel flags {player.channel_flags!r}, expected 0..{ALL_CHANNELS}")

        return

    channels = player.stream_channels
    if len(channels) > CHANNELS:
        yield player, f"has {len(channels)!r} stream channels, expected at most {CHANNELS}"
    elif any(not 0 <= channel < CHANNELS for channel in channels):
        yield player, f"plays streams on channels other than 0..{CHANNELS - 1}: {channels!r}"

    defaults = _STREAM_PLAYER_DEFAULTS
    if (
        player.playable_sound_count != defaults.playable_sound_count
        or player.heap_size != defaults.heap_size
        or player.channel_flags != defaults.channel_flags
    ):
        yield player, "has sequence-player settings on a stream player"


def _group(group: Group, tables: Tables) -> Iterator[Problem]:
    for load in group.loads:
        item = load.item
        if item is None:
            if load not in tables.layout.group_items:
                yield group, "has an empty load without an original DS group record"
        elif kind_of(item) is None:
            yield group, f"loads unsupported DS group item {type(item).__name__!r}"
        elif isinstance(item, SequenceSound) and tables.set_of(item) is not None:
            yield group, "loads an individual sequence-archive sound instead of the whole archive"


def _too_high(tables: Tables, item: object, highest: int) -> bool:
    return tables.numbered(item) and tables.number(item) > highest


def _peek(file: SoundFile, peeked: Peeked) -> object:
    try:
        return peeked.contents(file)
    except _DATA_ERRORS:
        # General validation owns malformed file diagnostics. This pass checks representability.
        return None
