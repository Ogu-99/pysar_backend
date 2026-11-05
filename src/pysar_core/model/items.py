"""Represent archive items and their relationships in memory.

Sounds, banks and groups refer to other items directly and compare by
identity. Format adapters assign numeric IDs when saving. SoundArchive owns
the item lists and validates edits. The reference metadata here lets those
checks follow relationships without depending on a file format.
"""

import enum
import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from pysar_core.codec.channels import stereo_pairs
from pysar_core.errors import InUseError
from pysar_core.formats.nw.common import SHARED_AUX_BUSES
from pysar_core.formats.nw.grp import LoadFlag
from pysar_core.formats.nw.stm import SURROUND_MODE_NORMAL
from pysar_core.model.files import SoundFile, WaveArchive
from pysar_core.sequence.commands import FULL_VOLUME, PAN_CENTER
from pysar_core.sounds.streams import LPF_OPEN

PAN_MODE_DUAL = 0
PAN_MODE_BALANCE = 1

PAN_CURVE_SQRT = 0
PAN_CURVE_SQRT_0DB = 1
PAN_CURVE_SQRT_0DB_CLAMP = 2
PAN_CURVE_SINCOS = 3
PAN_CURVE_SINCOS_0DB = 4
PAN_CURVE_SINCOS_0DB_CLAMP = 5
PAN_CURVE_LINEAR = 6
PAN_CURVE_LINEAR_0DB = 7
PAN_CURVE_LINEAR_0DB_CLAMP = 8

DECAY_CURVE_LOG = 1
DECAY_CURVE_LINEAR = 2

SOUND_3D_NO_VOLUME = 1 << 0
SOUND_3D_NO_PAN = 1 << 1
SOUND_3D_NO_SURROUND_PAN = 1 << 2
SOUND_3D_NO_PRIORITY = 1 << 3
SOUND_3D_FILTER = 1 << 4

DEFAULT_PRIORITY = 64
DEFAULT_STREAM_BUFFER_TIMES = 1

ALL_CHANNELS = 0xFFFF


@dataclass(eq=False, slots=True, repr=False)
class Player:
    name: str | None
    playable_sound_count: int = 1
    heap_size: int = 0
    channel_flags: int = ALL_CHANNELS
    stream_channels: list[int] | None = None

    def __repr__(self) -> str:
        return f"<{describe(self)}>"


@dataclass(slots=True)
class Sound3D:
    flags: int = 0
    decay_curve: int = DECAY_CURVE_LOG
    decay_ratio: float = 0.5
    doppler_factor: int = 0


@dataclass(eq=False, slots=True, repr=False)
class Bank:
    name: str | None
    file: SoundFile | None
    wave_archives: list[WaveArchive] = field(default_factory=list)
    wave_archive_slots: list[int] = field(default_factory=list)
    wave_system: SoundFile | None = None

    def __repr__(self) -> str:
        return f"<{describe(self)}>"


@dataclass(eq=False, slots=True, kw_only=True, repr=False)
class Sound:
    name: str | None
    file: SoundFile | None
    player: Player | None
    volume: int = FULL_VOLUME
    player_priority: int = DEFAULT_PRIORITY
    remote_filter: int = 0
    pan_mode: int = PAN_MODE_DUAL
    pan_curve: int = PAN_CURVE_SQRT
    actor_player_id: int = 0
    user_params: list[int] = field(default_factory=lambda: [0, 0])
    sound_3d: Sound3D | None = field(default_factory=Sound3D)
    front_bypass: bool = False
    game_switches: int = 0

    def __repr__(self) -> str:
        return f"<{describe(self)}>"


def _no_fx_sends() -> list[int]:
    return [0] * SHARED_AUX_BUSES


def _main_send_only() -> list[int]:
    return [FULL_VOLUME, *_no_fx_sends()]


@dataclass(slots=True)
class StreamSoundTrack:
    channels: list[int] = field(default_factory=list)
    volume: int = FULL_VOLUME
    pan: int = PAN_CENTER
    surround_pan: int = 0
    surround_mode: int = SURROUND_MODE_NORMAL
    main_send: int = FULL_VOLUME
    fx_sends: list[int] = field(default_factory=_no_fx_sends)
    lpf_freq: int = LPF_OPEN
    biquad_type: int = 0
    biquad_value: int = 0


def stereo_tracks(channel_count: int) -> list[StreamSoundTrack]:
    return [StreamSoundTrack(pair) for pair in stereo_pairs(channel_count)]


class StreamFileType(enum.IntEnum):
    STREAM = 1
    AAC = 2


@dataclass(eq=False, slots=True, kw_only=True, repr=False)
class StreamSound(Sound):
    channel_count: int = 2
    track_flags: int = 1
    start_position: int = 0
    tracks: list[StreamSoundTrack] | None = None
    pitch: float = 1.0
    main_send: int = FULL_VOLUME
    fx_sends: list[int] = field(default_factory=_no_fx_sends)
    prefetch: SoundFile | None = None
    file_type: StreamFileType = StreamFileType.STREAM
    loop: tuple[int, int] | None = None
    force_stereo: bool = False
    channel_control: int | None = None


@dataclass(eq=False, slots=True, kw_only=True, repr=False)
class WaveSound(Sound):
    index: int = 0
    track_count: int = 1
    channel_priority: int = DEFAULT_PRIORITY
    release_priority_fix: bool = False
    archive_sends: list[int] = field(default_factory=_main_send_only)


@dataclass(eq=False, slots=True, kw_only=True, repr=False)
class SequenceSound(Sound):
    start_offset: int = 0
    banks: list[Bank | None] = field(default_factory=list)
    track_flags: int = 1
    channel_priority: int = DEFAULT_PRIORITY
    release_priority_fix: bool = False
    audible_switches: int = 0
    chord_table: int | None = None


@dataclass(eq=False, slots=True, repr=False)
class SoundSet:
    name: str | None
    sounds: list[Sound] = field(default_factory=list)
    wave_archives: list[WaveArchive] = field(default_factory=list)
    file: SoundFile | None = None

    def __repr__(self) -> str:
        return f"<{describe(self)}>"


GroupFile = SoundFile | WaveArchive


@dataclass(eq=False, slots=True)
class GroupItem:
    file: GroupFile
    copy: GroupFile | None = None

    @property
    def copy_or_file(self) -> GroupFile:
        return self.copy if self.copy is not None else self.file


Loadable = Sound | SoundSet | Bank | WaveArchive


@dataclass(eq=False, slots=True)
class GroupLoad:
    item: Loadable | None
    parts: LoadFlag = LoadFlag.ALL


@dataclass(eq=False, slots=True, repr=False)
class Group:
    name: str | None
    items: list[GroupItem] = field(default_factory=list)
    external_path: str | None = None
    linked: bool = False
    loads: list[GroupLoad] = field(default_factory=list)
    stored: bool = True

    @property
    def files(self) -> list[GroupFile]:
        return [item.file for item in self.items]

    def __repr__(self) -> str:
        return f"<{describe(self)}>"


@dataclass(slots=True)
class PlayerLimits:
    sequence_sounds: int = 64
    sequence_tracks: int = 64
    stream_sounds: int = 4
    stream_tracks: int = 4
    stream_channels: int = 8
    wave_sounds: int = 64
    wave_tracks: int = 64
    stream_buffer_times: int = DEFAULT_STREAM_BUFFER_TIMES


Item = Sound | SoundSet | Bank | Player | Group | SoundFile | WaveArchive

LIST_NAMES: dict[type, str] = {
    Sound: "sounds",
    SoundSet: "sound_sets",
    Bank: "banks",
    Player: "players",
    Group: "groups",
    SoundFile: "files",
    WaveArchive: "wave_archives",
}

REFERENCES: dict[type, dict[str, type]] = {
    SoundFile: {"wave_archive": WaveArchive},
    Sound: {"file": SoundFile, "player": Player},
    SequenceSound: {"banks": Bank},
    StreamSound: {"prefetch": SoundFile},
    Bank: {"file": SoundFile, "wave_archives": WaveArchive, "wave_system": SoundFile},
    SoundSet: {"sounds": Sound, "wave_archives": WaveArchive, "file": SoundFile},
}


def list_name(kind: type) -> str:
    """Return the name of the archive's list that items of a kind belong in.

    Raises TypeError for a kind that isn't an item.
    """
    for base in kind.__mro__:
        name = LIST_NAMES.get(base)
        if name is not None:
            return name

    raise TypeError(f"{kind.__name__} isn't an archive item.")


def references_of(kind: type) -> dict[str, type]:
    """Return the fields by which items of a kind refer to other items."""
    references: dict[str, type] = {}
    for base in reversed(kind.__mro__):
        references.update(REFERENCES.get(base, {}))

    return references


def refers_to(user: object, name: str, item: object) -> bool:
    """Return whether a field of an item refers to another item."""
    value = getattr(user, name)
    if isinstance(value, list):
        return any(each is item for each in value)

    return value is item


def kind_name(kind: type) -> str:
    """Return the name of a kind of item in words, like "stream sound"."""
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", kind.__name__).lower()


def describe(item: object) -> str:
    """Return a description for messages, like "StreamSound 'BGM_TITLE'"."""
    name = getattr(item, "name", None)
    kind = type(item).__name__
    return f"{kind} {name!r}" if name else kind


def in_use_error(item: object, users: Sequence[object]) -> InUseError:
    """Build a removal error from a nonempty list of referring items."""
    count = f"{len(users)} items" if len(users) > 1 else "1 item"
    example = describe(users[0])
    return InUseError(
        f"{describe(item)} is still used by {count}, for example {example}.",
        item=item,
        users=users,
    )
