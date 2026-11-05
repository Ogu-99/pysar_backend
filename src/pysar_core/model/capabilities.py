"""Describe which settings and item types each archive family supports.

Editors and validation use capabilities_of() for family-wide limits and
defaults. Version-specific support belongs to model.families. The tables
are shared between archives and must not be mutated by callers.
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

# A setting of a kind of item: the kind, and the name of the attribute.
Setting = tuple[type, str]


@dataclass(frozen=True, slots=True)
class Capabilities:
    """What the archives of a family can store."""

    user_params: int
    # How many banks a sequence sound plays with. The Wii needs exactly one.
    banks_per_sequence: int
    # Whether wave archives are items with a name and a file of their own,
    # instead of belonging to the file of a bank or wave sound.
    wave_archive_items: bool
    # Whether the instruments of a bank name its wave archives by their place
    # in the bank's list, like the DS's, instead of their number in the
    # archive.
    bank_wave_archive_slots: bool
    # Whether names are unique across all kinds of items, not just among the
    # items of one kind.
    shared_namespace: bool
    # How finely the decay ratio of 3D sounds is stored: in steps of one over
    # this, from 0 up to below 1, or as any float for None.
    decay_ratio_steps: int | None
    sound_sets: bool
    names_left_out: bool
    # Whether groups can be stored in files of their own, next to the
    # archive, which then hold the only data of their files.
    group_files: bool
    # The settings that no version of the platform stores, with the value its
    # archives load with. Saving anything else fails.
    unstored: Mapping[Setting, Any]
    # The game reads files in blocks of this many bytes, so their sizes should
    # be multiples of it. None where nothing like that is known.
    read_alignment: int | None
    # How many effect buses sounds send to, which the lists of sends of stream
    # sounds can't have more of.
    aux_buses: int
    # The most channels and tracks of a stream that the game plays.
    stream_channels: int
    stream_tracks: int
    # The highest priority of a sound and of its notes, 127 in the SDK's
    # families.
    max_priority: int = 127
    # Whether pysar_core only opens the family's archives so far: it doesn't
    # save them, and sounds aren't pasted into them.
    read_only: bool = False
    # Whether the tracks of sequences pick the banks of the archive by a
    # number of the banks' own, like the ids of JAudio2's IBNKs, instead of
    # the banks the sound names, see wave_systems.numbered_banks().
    archive_banks: bool = False
    # Whether banks find their waves by id in a wave system, a file of its
    # own that names their wave archives, Bank.wave_system, like JAudio2's.
    wave_systems: bool = False
    # Whether the velocity regions of banks name the wave system of their
    # wave by its id, any of the archive's, like JAudio1's, rather than the
    # bank's own: a bank's wave archives are those of all the wave systems
    # it plays from, the first of them Bank.wave_system.
    wave_system_ids: bool = False
    makes_new: bool = True
    # Whether the game knows where a sequence sound starts, so that safe mode
    # keeps it at its label. JAudio2's sounds start where tables say that
    # saving builds from the sounds, which the game finds by their ids.
    labeled_starts: bool = True
    # Whether the game knows a sound by its set and its place in the set,
    # like JAudio1's sounds by their category and their index there, so that
    # a sound added at the end of a set of the game takes the next id and
    # leaves the others theirs, which safe mode lets it.
    ids_within_sets: bool = False
    # The highest game switches a sound's record stores (Sound.game_switches),
    # where the family stores them: JAudio2's sound_sw is 16 bits, the
    # switches of JAudio1's records 32.
    max_game_switches: int = 0xFFFFFFFF
    # The kinds of items whose names the archives don't store, but which get
    # names as they open from what they store, like JAudio2's players, which
    # are named after their groups: another name is gone once saved.
    made_up_names: frozenset[type] = frozenset()

    def stores(self, kind: type, name: str) -> bool:
        """Return whether the platform stores a setting of a kind of items."""
        return not any((base, name) in self.unstored for base in kind.__mro__)

    def stores_names(self, kind: type) -> bool:
        """Return whether the archives store the names of a kind of items."""
        return not any(base in self.made_up_names for base in kind.__mro__)


_NO_LIMITS = {
    field.name: getattr(PlayerLimits(), field.name) for field in fields(PlayerLimits)
}

# The Wii stores the decay ratio of 3D sounds in a byte, in steps of 1/256.
WII_DECAY_RATIO_STEPS = 256

# The Wii reads files from the disc in blocks of 0x20 bytes.
WII_READ_ALIGNMENT = 0x20

# The Wii has three effect buses, A, B and C.
WII_AUX_BUSES = 3

# The DS plays streams of one or two channels, as one track.
NITRO_STREAM_CHANNELS = 2

# The settings of a new stream sound, which DS archives don't store.
_NEW_STREAM_SOUND = StreamSound(name=None, file=None, player=None)

# What only the DS stores, which the other platforms load with these values:
# the channels of its players, its players of streams, and streams that play
# mono in stereo.
_NITRO_ONLY = {
    (Player, "channel_flags"): ALL_CHANNELS,
    (Player, "stream_channels"): None,
    (StreamSound, "force_stereo"): False,
}

# What only JAudio2 stores, which the SDK's families load with these values:
# the wave systems of banks, and what its sound table stores of sounds
# besides their settings.
_JAUDIO_ONLY: dict[Setting, Any] = {
    (Bank, "wave_system"): None,
    (Sound, "game_switches"): 0,
    (SequenceSound, "audible_switches"): 0,
    (SequenceSound, "chord_table"): None,
    (StreamSound, "channel_control"): None,
}

# DS players reserve their own channels. Groups load items from the archive
# rather than storing copies of their files.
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
        (PlayerLimits, "stream_buffer_times"): DEFAULT_STREAM_BUFFER_TIMES,
        **_NITRO_ONLY,
        **_JAUDIO_ONLY,
    },
    read_alignment=WII_READ_ALIGNMENT,
    aux_buses=WII_AUX_BUSES,
    stream_channels=rstm.MAX_CHANNELS,
    stream_tracks=rstm.MAX_TRACKS,
)

# The 3DS, Wii U and Switch share one format, and with it what they store.
# The Wii U and the Switch store more than the 3DS.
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
        # The Wii Remote's speaker
        (Sound, "remote_filter"): 0,
        (StreamSound, "start_position"): 0,
        # The game reads external files whole
        (SoundFile, "external_size"): 0,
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
        if setting != (Sound, "remote_filter")
    },
    aux_buses=AUX_BUSES[Platform.WII_U],
    stream_channels=stm.PLAYED_CHANNELS[Platform.WII_U],
    stream_tracks=stm.PLAYED_TRACKS[Platform.WII_U],
)

# The streams of JAudio2 have up to 6 channels, which play in stereo pairs.
JAUDIO2_STREAM_TRACKS = ast.CHANNEL_MAX // 2
# A stream sound of JAudio2 plays every track of its stream.
JAUDIO2_TRACK_FLAGS = (1 << JAUDIO2_STREAM_TRACKS) - 1
# The settings a new sequence sound has, which JAudio2 doesn't store.
_NEW_SEQUENCE_SOUND = SequenceSound(name=None, file=None, player=None)

# JAudio sequences choose banks by IBNK ID, and wave systems describe .aw
# files. Its players and sets represent sound-table categories.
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
        # A stream sound plays all channels of its stream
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
        (StreamSound, "force_stereo"): False,
        # The records of streams have no sound_sw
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
    # The game reads the BAA whole, and the streams in blocks of their own
    read_alignment=None,
    aux_buses=0,
    stream_channels=ast.CHANNEL_MAX,
    stream_tracks=JAUDIO2_STREAM_TRACKS,
    # The sound table stores priorities in a byte
    max_priority=0xFF,
    archive_banks=True,
    wave_systems=True,
    # An archive is the AudioRes folder it's opened from, see model/jaudio/
    makes_new=False,
    labeled_starts=False,
    # The game plays a sound by its section, its group and its index there
    ids_within_sets=True,
    max_game_switches=0xFFFF,
    # Players are named after their groups, banks and wave archives after the
    # .aw files of their wave systems
    made_up_names=frozenset({Player, Bank, WaveArchive}),
)

# JAudio1 also stores stream pitch and switches. Its bank regions select
# wave systems by ID.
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

CAPABILITIES: Mapping[Family, Capabilities] = {
    Family.ALTO: replace(
        _CAFE,
        read_only=True,
        makes_new=False,
        sound_sets=False,
        group_files=False,
        wave_archive_items=False,
        user_params=0,
        banks_per_sequence=0,
        unstored={},
        read_alignment=None,
    ),
    Family.NITRO: _NITRO,
    Family.NW4R: _NW4R,
    Family.CTR: _CTR,
    # The Wii U and the Switch store the same
    Family.CAFE: _CAFE,
    Family.JAUDIO1: _JAUDIO1,
    Family.JAUDIO2: _JAUDIO2,
}


def capabilities_of(archive: "SoundArchive") -> Capabilities:
    """Return what the archives of an archive's family can store.

    Raises UnsupportedError for a family pysar_core doesn't support yet.
    """
    capabilities = CAPABILITIES.get(archive.family)
    if capabilities is None:
        raise UnsupportedError(
            f"{platform_named(archive.family, archive.platform)} "
            "sound archives aren't supported yet."
        )

    return capabilities
