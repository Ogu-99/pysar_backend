"""Describe the settings supported by each archive family.

Editors and validation call capabilities_of() for family limits and defaults. Version rules live in model.families.
These tables are shared across archives. Callers must not mutate them or the values in unstored.
"""

from collections.abc import Mapping
from dataclasses import dataclass, fields, replace
from typing import TYPE_CHECKING, Any

from pysar_core.errors import UnsupportedError
from pysar_core.formats.jaudio import afc
from pysar_core.formats.jaudio import strm as ast
from pysar_core.formats.nw import stm
from pysar_core.formats.nw.common import AUX_BUSES
from pysar_core.formats.nw4r import rstm
from pysar_core.formats.support import platform_named
from pysar_core.model.files import SoundFile, StoredFile, WaveArchive
from pysar_core.model.items import (
    ALL_CHANNELS,
    DEFAULT_PRIORITY,
    DEFAULT_STREAM_BUFFER_TIMES,
    PAN_CURVE_LINEAR,
    PAN_CURVE_SQRT,
    PAN_MODE_DUAL,
    Bank,
    Group,
    Player,
    PlayerLimits,
    SequenceSound,
    Sound,
    SoundSet,
    StreamFileType,
    StreamSound,
    WaveSound,
)
from pysar_core.platform import Family, Platform
from pysar_core.sequence.commands import FULL_VOLUME

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


Setting = tuple[type, str]


@dataclass(frozen=True, slots=True)
class Capabilities:
    """Describe which model values a family can save.

    Attributes:
        banks_per_sequence: Maximum bank references per sequence. Wii sequences require exactly one.
        wave_archive_items: Wave archives have their own entries instead of belonging to a bank or wave sound file.
        bank_wave_archive_slots: Instruments use positions in the bank's wave archive list instead of archive-wide IDs.
        shared_namespace: Names must be unique across item kinds.
        decay_ratio_steps: Store ratios in increments of 1 / decay_ratio_steps below 1. None permits any float.
        group_files: Groups may hold file data outside the main archive.
        unstored: Default values for settings the family cannot save. Nondefault values are rejected.
        read_alignment: Required file size multiple in bytes. None means no known alignment requirement.
        aux_buses: Maximum number of effect sends on a sound.
        stream_channels: Maximum number of playable channels per stream.
        stream_tracks: Maximum number of playable tracks per stream.
        max_priority: Highest sound or note priority.
        read_only: Opening is supported. Saving and importing are unavailable.
        archive_banks: Sequence tracks select archive banks by bank ID instead of the sound's bank list.
        wave_systems: Banks resolve sample IDs through a separate wave system file.
        wave_system_ids: Bank regions may select any wave system by ID. Bank.wave_system names only the first one.
        labeled_starts: Safe mode preserves each sequence's starting label because the game may refer to it.
        ids_within_sets: A sound's ID includes its position within a set. Appending to a set preserves existing IDs.
        max_game_switches: Highest supported Sound.game_switches value.
        made_up_names: Item kinds whose names are inferred when opening and cannot be saved.
    """

    user_params: int

    banks_per_sequence: int

    wave_archive_items: bool

    bank_wave_archive_slots: bool

    shared_namespace: bool

    decay_ratio_steps: int | None
    sound_sets: bool
    names_left_out: bool

    group_files: bool

    unstored: Mapping[Setting, Any]

    read_alignment: int | None

    aux_buses: int

    stream_channels: int
    stream_tracks: int

    max_priority: int = 127

    read_only: bool = False

    archive_banks: bool = False

    wave_systems: bool = False

    wave_system_ids: bool = False
    makes_new: bool = True

    labeled_starts: bool = True

    ids_within_sets: bool = False

    max_game_switches: int = 0xFFFFFFFF

    made_up_names: frozenset[type] = frozenset()

    def stores(self, kind: type, name: str) -> bool:
        """Check whether the family stores this field. Include inherited restrictions."""
        return not any((base, name) in self.unstored for base in kind.__mro__)

    def stores_names(self, kind: type) -> bool:
        """Check whether names survive saving for this kind and its subclasses."""
        return not any(base in self.made_up_names for base in kind.__mro__)


_NO_LIMITS = {field.name: getattr(PlayerLimits(), field.name) for field in fields(PlayerLimits)}


# Wii stores the ratio as an unsigned byte scaled by 1/256.
WII_DECAY_RATIO_STEPS = 256


# Wii disc reads use 32-byte blocks.
WII_READ_ALIGNMENT = 0x20


WII_AUX_BUSES = 3


NITRO_STREAM_CHANNELS = 2


_NEW_STREAM_SOUND = StreamSound(name=None, file=None, player=None)


_NITRO_ONLY = {
    (Player, "channel_flags"): ALL_CHANNELS,
    (Player, "stream_channels"): None,
    (StreamSound, "force_stereo"): False,
}


_JAUDIO_ONLY: dict[Setting, Any] = {
    (Bank, "wave_system"): None,
    (Sound, "game_switches"): 0,
    (SequenceSound, "audible_switches"): 0,
    (SequenceSound, "chord_table"): None,
    (StreamSound, "channel_control"): None,
}


_NITRO = Capabilities(
    user_params=0,
    banks_per_sequence=1,
    wave_archive_items=True,
    bank_wave_archive_slots=True,
    shared_namespace=False,
    decay_ratio_steps=None,
    sound_sets=True,
    names_left_out=True,
    group_files=False,
    unstored={
        (Sound, "remote_filter"): 0,
        (Sound, "pan_mode"): PAN_MODE_DUAL,
        (Sound, "pan_curve"): PAN_CURVE_LINEAR,
        (Sound, "actor_player_id"): 0,
        (Sound, "user_params"): [],
        (Sound, "sound_3d"): None,
        (Sound, "front_bypass"): False,
        (SequenceSound, "release_priority_fix"): False,
        (StreamSound, "channel_count"): _NEW_STREAM_SOUND.channel_count,
        (StreamSound, "track_flags"): _NEW_STREAM_SOUND.track_flags,
        (StreamSound, "start_position"): 0,
        (StreamSound, "tracks"): None,
        (StreamSound, "pitch"): 1.0,
        (StreamSound, "main_send"): FULL_VOLUME,
        (StreamSound, "fx_sends"): [],
        (StreamSound, "prefetch"): None,
        (StreamSound, "file_type"): StreamFileType.STREAM,
        (StreamSound, "loop"): None,
        (StreamSound, "end"): None,
        (StreamSound, "decode_mode"): 0,
        (SoundSet, "wave_archives"): [],
        (Group, "items"): [],
        (Group, "external_path"): None,
        (Group, "linked"): False,
        (Group, "stored"): True,
        (StoredFile, "external_path"): None,
        (SoundFile, "external_size"): 0,
        **{(PlayerLimits, name): value for name, value in _NO_LIMITS.items()},
        **_JAUDIO_ONLY,
    },
    read_alignment=None,
    aux_buses=0,
    stream_channels=NITRO_STREAM_CHANNELS,
    stream_tracks=1,
)

_NW4R = Capabilities(
    user_params=2,
    banks_per_sequence=1,
    wave_archive_items=False,
    bank_wave_archive_slots=False,
    shared_namespace=False,
    decay_ratio_steps=WII_DECAY_RATIO_STEPS,
    sound_sets=False,
    names_left_out=False,
    group_files=False,
    unstored={
        (Sound, "front_bypass"): False,
        (Group, "linked"): False,
        (Group, "loads"): [],
        (Group, "stored"): True,
        (WaveArchive, "load_individually"): False,
        (StreamSound, "tracks"): None,
        (StreamSound, "pitch"): 1.0,
        (StreamSound, "main_send"): FULL_VOLUME,
        (StreamSound, "fx_sends"): [0, 0],
        (WaveSound, "archive_sends"): [FULL_VOLUME, 0, 0],
        (StreamSound, "prefetch"): None,
        (StreamSound, "file_type"): StreamFileType.STREAM,
        (StreamSound, "loop"): None,
        (StreamSound, "end"): None,
        (StreamSound, "decode_mode"): 0,
        (PlayerLimits, "stream_buffer_times"): DEFAULT_STREAM_BUFFER_TIMES,
        **_NITRO_ONLY,
        **_JAUDIO_ONLY,
    },
    read_alignment=WII_READ_ALIGNMENT,
    aux_buses=WII_AUX_BUSES,
    stream_channels=rstm.MAX_CHANNELS,
    stream_tracks=rstm.MAX_TRACKS,
)


# The settings of Opus stream sounds, which only the Switch's archives of the Wii U's family have
_OPUS_ONLY: dict[tuple[type, str], Any] = {(StreamSound, "end"): None, (StreamSound, "decode_mode"): 0}

_CTR = Capabilities(
    user_params=4,
    banks_per_sequence=4,
    wave_archive_items=True,
    bank_wave_archive_slots=False,
    shared_namespace=True,
    decay_ratio_steps=None,
    sound_sets=True,
    names_left_out=True,
    group_files=True,
    unstored={
        (Sound, "remote_filter"): 0,
        (StreamSound, "start_position"): 0,
        (SoundFile, "external_size"): 0,
        **_OPUS_ONLY,
        **_NITRO_ONLY,
        **_JAUDIO_ONLY,
    },
    read_alignment=None,
    aux_buses=AUX_BUSES[Platform.THREE_DS],
    stream_channels=stm.PLAYED_CHANNELS[Platform.THREE_DS],
    stream_tracks=stm.PLAYED_TRACKS[Platform.THREE_DS],
)
_CAFE = replace(
    _CTR,
    unstored={
        setting: value
        for setting, value in _CTR.unstored.items()
        if setting != (Sound, "remote_filter") and setting not in _OPUS_ONLY
    },
    aux_buses=AUX_BUSES[Platform.WII_U],
    stream_channels=stm.PLAYED_CHANNELS[Platform.WII_U],
    stream_tracks=stm.PLAYED_TRACKS[Platform.WII_U],
)


# JAudio2 plays stream channels in stereo pairs.
JAUDIO2_STREAM_TRACKS = ast.CHANNEL_MAX // 2

JAUDIO2_TRACK_FLAGS = (1 << JAUDIO2_STREAM_TRACKS) - 1

_NEW_SEQUENCE_SOUND = SequenceSound(name=None, file=None, player=None)


_JAUDIO2 = Capabilities(
    user_params=0,
    banks_per_sequence=0,
    wave_archive_items=True,
    bank_wave_archive_slots=False,
    shared_namespace=False,
    decay_ratio_steps=None,
    sound_sets=True,
    names_left_out=False,
    group_files=False,
    unstored={
        (Sound, "remote_filter"): 0,
        (Sound, "pan_mode"): PAN_MODE_DUAL,
        (Sound, "pan_curve"): PAN_CURVE_SQRT,
        (Sound, "actor_player_id"): 0,
        (Sound, "user_params"): [],
        (Sound, "sound_3d"): None,
        (Sound, "front_bypass"): False,
        (SequenceSound, "banks"): [],
        (SequenceSound, "track_flags"): _NEW_SEQUENCE_SOUND.track_flags,
        (SequenceSound, "channel_priority"): DEFAULT_PRIORITY,
        (SequenceSound, "release_priority_fix"): False,
        (StreamSound, "channel_count"): 0,
        (StreamSound, "track_flags"): JAUDIO2_TRACK_FLAGS,
        (StreamSound, "start_position"): 0,
        (StreamSound, "tracks"): None,
        (StreamSound, "pitch"): 1.0,
        (StreamSound, "main_send"): FULL_VOLUME,
        (StreamSound, "fx_sends"): [],
        (StreamSound, "prefetch"): None,
        (StreamSound, "file_type"): StreamFileType.STREAM,
        (StreamSound, "loop"): None,
        (StreamSound, "end"): None,
        (StreamSound, "decode_mode"): 0,
        (StreamSound, "force_stereo"): False,
        (StreamSound, "game_switches"): 0,
        (Player, "playable_sound_count"): 1,
        (Player, "heap_size"): 0,
        (Player, "channel_flags"): ALL_CHANNELS,
        (Player, "stream_channels"): None,
        (Bank, "wave_archive_slots"): [],
        (SoundSet, "wave_archives"): [],
        (SoundSet, "file"): None,
        (Group, "items"): [],
        (Group, "loads"): [],
        (Group, "external_path"): None,
        (Group, "linked"): False,
        (Group, "stored"): True,
        (WaveArchive, "load_individually"): False,
        (SoundFile, "external_size"): 0,
        **{(PlayerLimits, name): value for name, value in _NO_LIMITS.items()},
    },
    read_alignment=None,
    aux_buses=0,
    stream_channels=ast.CHANNEL_MAX,
    stream_tracks=JAUDIO2_STREAM_TRACKS,
    max_priority=0xFF,
    archive_banks=True,
    wave_systems=True,
    makes_new=False,
    labeled_starts=False,
    ids_within_sets=True,
    max_game_switches=0xFFFF,
    made_up_names=frozenset({Player, Bank, WaveArchive}),
)


_JAUDIO1 = replace(
    _JAUDIO2,
    unstored={
        **{
            setting: value
            for setting, value in _JAUDIO2.unstored.items()
            if setting not in {(StreamSound, "pitch"), (StreamSound, "game_switches")}
        },
        (StreamSound, "track_flags"): 1,
        (SequenceSound, "audible_switches"): 0,
        (SequenceSound, "chord_table"): None,
        (StreamSound, "channel_control"): None,
    },
    stream_channels=afc.CHANNELS,
    stream_tracks=1,
    read_only=False,
    wave_system_ids=True,
    makes_new=False,
    ids_within_sets=True,
    max_game_switches=0xFFFFFFFF,
)

# Alto stores recordings and their BARS entry names. Channel counts and track flags follow the recordings.
_LOADED_RECORDING = StreamSound(name=None, file=None, player=None, user_params=[], sound_3d=None)
_RECORDING_SETTINGS = {"name", "file", "player", "channel_count", "track_flags"}
_ALTO_UNSTORED: dict[Setting, Any] = {
    **{
        (StreamSound, each.name): getattr(_LOADED_RECORDING, each.name)
        for each in fields(StreamSound)
        if each.name not in _RECORDING_SETTINGS
    },
    **{(Player, each.name): getattr(Player(None), each.name) for each in fields(Player) if each.name != "name"},
    **{(PlayerLimits, name): value for name, value in _NO_LIMITS.items()},
}

CAPABILITIES: Mapping[Family, Capabilities] = {
    Family.ALTO: replace(
        _CAFE,
        makes_new=False,
        sound_sets=False,
        names_left_out=False,
        group_files=False,
        wave_archive_items=False,
        user_params=0,
        banks_per_sequence=0,
        unstored=_ALTO_UNSTORED,
        read_alignment=None,
        made_up_names=frozenset({Player}),
    ),
    Family.NITRO: _NITRO,
    Family.NW4R: _NW4R,
    Family.CTR: _CTR,
    Family.CAFE: _CAFE,
    Family.JAUDIO1: _JAUDIO1,
    Family.JAUDIO2: _JAUDIO2,
}


def capabilities_of(archive: "SoundArchive") -> Capabilities:
    """Look up the archive family's shared capability table.

    Raises:
        UnsupportedError: If the family has no model adapter.
    """
    capabilities = CAPABILITIES.get(archive.family)
    if capabilities is None:
        raise UnsupportedError(f"unsupported sound archives for {platform_named(archive.family, archive.platform)!r}")

    return capabilities
