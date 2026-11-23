"""Classify archive fields by their safe-mode restrictions.

FREE fields control playback without changing game-facing contracts. GAME fields preserve original metadata.
INTERFACE fields require a playback-contract comparison. REFUSED fields cannot change even on added wave_contents.

Rules follow class inheritance. Unknown fields on recognized item types default to GAME.
"""

import enum
from dataclasses import fields

from pysar_core.model.files import SoundFile, StoredFile, WaveArchive
from pysar_core.model.items import (
    Bank,
    Group,
    GroupItem,
    GroupLoad,
    Player,
    PlayerLimits,
    SequenceSound,
    Sound,
    Sound3D,
    SoundSet,
    StreamSound,
    StreamSoundTrack,
    WaveSound,
)


class Rule(enum.Enum):
    FREE = "free"
    GAME = "game"
    INTERFACE = "interface"
    REFUSED = "refused"


FREE = Rule.FREE
GAME = Rule.GAME
INTERFACE = Rule.INTERFACE
REFUSED = Rule.REFUSED


def _free(kind: type) -> dict[str, Rule]:
    return {each.name: FREE for each in fields(kind)}


ARCHIVE_FIELDS: dict[str, Rule] = {"target": REFUSED, "names_left_out": REFUSED, "limits": FREE}
FIELDS: dict[type, dict[str, Rule]] = {
    PlayerLimits: _free(PlayerLimits),
    # DS stream players have separate numeric IDs from sequence players.
    Player: {
        "name": GAME,
        "playable_sound_count": FREE,
        "heap_size": FREE,
        "channel_flags": FREE,
        "stream_channels": GAME,
    },
    Sound3D: _free(Sound3D),
    Bank: {"name": GAME, "file": INTERFACE, "wave_archives": FREE, "wave_archive_slots": FREE, "wave_system": FREE},
    Sound: {
        "name": GAME,
        "file": FREE,
        "player": FREE,
        "volume": FREE,
        "player_priority": FREE,
        "remote_filter": FREE,
        "pan_mode": FREE,
        "pan_curve": FREE,
        "actor_player_id": GAME,
        "user_params": GAME,
        "sound_3d": FREE,
        "front_bypass": FREE,
        "game_switches": GAME,
    },
    StreamSoundTrack: _free(StreamSoundTrack),
    StreamSound: {
        "file": INTERFACE,
        "channel_count": FREE,
        "track_flags": FREE,
        "start_position": FREE,
        "tracks": INTERFACE,
        "pitch": FREE,
        "main_send": FREE,
        "fx_sends": FREE,
        "prefetch": FREE,
        "file_type": FREE,
        "loop": FREE,
        "end": FREE,
        "decode_mode": FREE,
        "force_stereo": FREE,
        "channel_control": FREE,
    },
    WaveSound: {
        "index": FREE,
        "track_count": FREE,
        "channel_priority": FREE,
        "release_priority_fix": FREE,
        "archive_sends": FREE,
    },
    SequenceSound: {
        "file": INTERFACE,
        "start_offset": INTERFACE,
        "banks": FREE,
        "track_flags": INTERFACE,
        "channel_priority": FREE,
        "release_priority_fix": FREE,
        "audible_switches": FREE,
        "chord_table": GAME,
    },
    SoundSet: {"name": GAME, "sounds": GAME, "wave_archives": GAME, "file": GAME},
    GroupItem: {"file": GAME, "copy": FREE},
    GroupLoad: {"item": GAME, "parts": GAME},
    Group: {"name": GAME, "items": GAME, "external_path": GAME, "linked": GAME, "loads": GAME, "stored": GAME},
    # Headerless file kinds come from their position in the archive.
    StoredFile: {"_data": INTERFACE, "external_path": GAME, "external_size": FREE, "declared": GAME},
    WaveArchive: {"name": GAME, "load_individually": GAME},
    SoundFile: {"wave_archive": FREE},
}


def rule_of(kind: type, name: str) -> Rule | None:
    """Find an inherited field rule.

    Unknown fields on recognized types use GAME. Unrecognized types return None.
    """
    if not any(base in FIELDS for base in kind.__mro__):
        return None

    for base in kind.__mro__:
        rule = FIELDS.get(base, {}).get(name)
        if rule is not None:
            return rule

    return GAME


def archive_rule(name: str) -> Rule:
    """Use GAME for archive attributes without an explicit rule."""
    return ARCHIVE_FIELDS.get(name, GAME)


REFUSALS = {
    "target": "can't change the versions the archive is saved in",
    "names_left_out": "cannot change whether the archive stores item names",
}


def refusal(text: str) -> str:
    """Add the safe-mode context to a rejected edit."""
    return f"safe mode protects the original game: {text}"
