"""Adapt early Wii archive records to the shared RSAR representation.

Known beta versions store plain offsets and combine fields separated in retail layouts. These readers and writers
translate those differences while keeping file placements available to the archive adapter.
"""

from dataclasses import field
from typing import TYPE_CHECKING, Annotated, Any, ClassVar

from pysar_core.binary import BinaryReader, Slot
from pysar_core.binary.structs import (
    Count,
    CString,
    Kind,
    Padding,
    ReadContext,
    Reserved,
    Struct,
    WriteContext,
    check_unstored,
    converted,
    offset_of,
    s32,
    shared_fields,
    u8,
    u32,
    unstored_error,
)
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats.nw4r.fields import WORD_SIZE, Offset, Table, TypedOffset
from pysar_core.formats.nw4r.rsar.info import (
    CHANNELS_FROM_STREAM,
    NO_STRING,
    SOUND_TYPE_SEQ,
    SOUND_TYPE_STRM,
    SOUND_TYPE_WAVE,
    TRACKS_FROM_SEQUENCE,
    BankInfo,
    FileInfo,
    FilePos,
    GroupInfo,
    GroupItemInfo,
    PlayerInfo,
    SeqSoundInfo,
    Sound3DParam,
    SoundCommonInfo,
    SoundInfo,
    StrmSoundInfo,
    WaveSoundInfo,
)
from pysar_core.formats.nw4r.rsar.versions import (
    ACTOR_PLAYERS,
    EXTERNAL_FILES,
    EXTERNAL_GROUPS,
    REMOTE_FILTERS,
    SOUND_3D_PARAMS,
    STREAM_START_POSITIONS,
    TRACK_ALLOCATION,
    USER_PARAMS,
)
from pysar_core.formats.string_trie import NONE
from pysar_core.versions import Feature, Version

if TYPE_CHECKING:
    from pysar_core.formats.nw4r.rsar.archive import Rsar

# External files use this group ID. Their position index then stores the path offset.
EXTERNAL_GROUP = NONE


class _BetaSeqSoundInfo(Struct, packed=True, size=0x1A):
    DATA_TYPE: ClassVar[int] = SOUND_TYPE_SEQ

    file_id: u32 = 0
    string_id: u32 = NO_STRING
    data_offset: u32 = 0
    bank_id: u32 = 0
    player_id: u32 = 0
    volume: u8 = 127
    player_priority: u8 = 64
    channel_priority: u8 = 64
    padding = Reserved(3)


class _BetaStrmSoundInfo(Struct, packed=True, size=0x14):
    DATA_TYPE: ClassVar[int] = SOUND_TYPE_STRM

    file_id: u32 = 0
    string_id: u32 = NO_STRING
    player_id: u32 = 0
    volume: u8 = 127
    player_priority: u8 = 64
    # The final word may encode a playback start position. Its meaning is not confirmed.
    padding = Reserved(6)


class _BetaWaveSoundInfo(Struct, packed=True, size=0x14):
    DATA_TYPE: ClassVar[int] = SOUND_TYPE_WAVE

    file_id: u32 = 0
    string_id: u32 = NO_STRING
    sub_no: s32 = 0
    player_id: u32 = 0
    volume: u8 = 127
    player_priority: u8 = 64
    channel_priority: u8 = 64
    padding = Reserved(1)


_BetaSoundInfo = _BetaSeqSoundInfo | _BetaStrmSoundInfo | _BetaWaveSoundInfo
_BETA_SOUNDS: dict[int, type[_BetaSoundInfo]] = {
    cls.DATA_TYPE: cls for cls in (_BetaSeqSoundInfo, _BetaStrmSoundInfo, _BetaWaveSoundInfo)
}


class _BetaSound3DParam(Struct, size=0x08):
    flags: u32 = 0
    decay_curve: u8 = 1
    decay_ratio: u8 = 0
    doppler_factor: u8 = 0
    padding = Padding(1)


_Beta3DParams = list[Offset[_BetaSound3DParam]]


class _BetaSoundTable(Struct):
    count = Count(u32, "sounds", "param3d")
    sounds: list[TypedOffset[_BetaSoundInfo]] = field(default_factory=list)
    param3d: Annotated[_Beta3DParams, SOUND_3D_PARAMS] = field(default_factory=list)


class _BetaBankInfo(Struct, size=0x08):
    string_id: u32 = NO_STRING
    file_id: u32 = 0


class _BetaPlayerInfo(Struct, size=0x0C):
    string_id: u32 = NO_STRING
    playable_sound_count: u8 = 1
    padding = Padding(3)
    heap_size: u32 = 0


class _BetaFilePosition(Kind):
    @property
    def alignment(self) -> int:
        return WORD_SIZE

    @property
    def format(self) -> str:
        return "II"

    @property
    def value_count(self) -> int:
        return 2

    def decode(self, context: ReadContext, values: tuple[Any, ...], offset: int) -> Any:
        position = FilePos(*values)
        if position.group_id != EXTERNAL_GROUP:
            return position

        version = context.version
        if version is not None and not EXTERNAL_FILES.available_in(version):
            raise UnsupportedError(f"external files in RSAR version {version} are not supported", offset=offset)

        return context.reader.cstring_at(context.required_base + position.index)

    def encode(self, context: WriteContext, value: Any, offset: int) -> tuple[Any, ...]:
        if isinstance(value, FilePos):
            if value.group_id == EXTERNAL_GROUP:
                raise WriteError("the external-file group ID is reserved for paths")

            return value.group_id, value.index

        base = context.required_base
        index = Slot(offset + offset_of(FilePos, "index"), "I")

        def point_at(target: int) -> None:
            context.writer.fill(index, target - base)

        context.write_later(CString(), value, point_at)
        return EXTERNAL_GROUP, 0


_FilePositionOrPath = Annotated[FilePos | str, _BetaFilePosition()]


class _BetaFileInfo(Struct):
    positions: Table[_FilePositionOrPath] = field(default_factory=list)


class _BetaGroupItemInfo(Struct, size=0x14):
    file_id: u32 = 0
    # Byte offset from the group's file-data base.
    offset: u32 = 0
    size: u32 = 0
    # Byte offset from the group's wave-data base.
    wave_data_offset: u32 = 0
    wave_data_size: u32 = 0


class BetaGroupInfo(Struct):
    string_id: u32 = NO_STRING
    # The same slot stores a group entry count in version 1.0.
    padding = Reserved(4)
    offset: u32 = 0
    size: u32 = 0
    wave_data_offset: u32 = 0
    wave_data_size: u32 = 0
    items: Table[_BetaGroupItemInfo] = field(default_factory=list)


class BetaInfo(Struct, size=0x14):
    sound_table: Offset[_BetaSoundTable] = field(default_factory=_BetaSoundTable)
    bank_table: Offset[Table[Offset[_BetaBankInfo]]] = field(default_factory=list)
    player_table: Offset[Table[Offset[_BetaPlayerInfo]]] = field(default_factory=list)
    file_table: Offset[Table[Offset[_BetaFileInfo]]] = field(default_factory=list)
    group_table: Offset[Table[Offset[BetaGroupInfo]]] = field(default_factory=list)


class BetaGroupTable(Struct):
    entries: Table[u32] = field(default_factory=list)


_UNSTORED_SOUND_FIELDS: list[tuple[type[Struct], str, Feature]] = [
    (SoundCommonInfo, "remote_filter", REMOTE_FILTERS),
    (SoundCommonInfo, "user_param", USER_PARAMS),
    (SoundCommonInfo, "actor_player_id", ACTOR_PLAYERS),
    (SoundCommonInfo, "param3d", SOUND_3D_PARAMS),
    (WaveSoundInfo, "alloc_track", TRACK_ALLOCATION),
    (StrmSoundInfo, "alloc_track_flag", TRACK_ALLOCATION),
    (StrmSoundInfo, "start_position", STREAM_START_POSITIONS),
]


def read_beta_info(reader: BinaryReader, body: int, rsar: "Rsar") -> None:
    info = BetaInfo.read(reader, body, base=body, version=rsar.version)
    table = info.sound_table
    params: list[_BetaSound3DParam | None] = [None] * len(table.sounds)
    if SOUND_3D_PARAMS.available_in(rsar.version):
        params = list(table.param3d)

    sounds = zip(table.sounds, params, strict=True)
    rsar.sounds = [_from_beta_sound(sound, param3d) for sound, param3d in sounds]
    rsar.banks = [converted(bank, BankInfo) for bank in info.bank_table]
    rsar.players = [converted(player, PlayerInfo) for player in info.player_table]

    # Beta file records omit sizes. Recover them from the owning groups.
    rsar.groups = [_from_beta_group(group) for group in info.group_table]
    rsar.files = [_from_beta_file(file, rsar.groups) for file in info.file_table]


def _from_beta_sound(sound: _BetaSoundInfo, param3d: _BetaSound3DParam | None) -> SoundCommonInfo:
    details: SoundInfo
    if isinstance(sound, _BetaSeqSoundInfo):
        details = converted(sound, SeqSoundInfo, alloc_track=TRACKS_FROM_SEQUENCE)
    elif isinstance(sound, _BetaStrmSoundInfo):
        details = StrmSoundInfo(alloc_channel_count=CHANNELS_FROM_STREAM)
    else:
        details = converted(sound, WaveSoundInfo)

    sound_3d = None if param3d is None else converted(param3d, Sound3DParam)
    return converted(sound, SoundCommonInfo, param3d=sound_3d, sound_info=details)


def _from_beta_group(group: BetaGroupInfo) -> GroupInfo:
    items = [converted(item, GroupItemInfo) for item in group.items]
    return converted(group, GroupInfo, items=items)


def _from_beta_file(file: _BetaFileInfo, groups: list[GroupInfo]) -> FileInfo:
    paths = [position for position in file.positions if isinstance(position, str)]
    stored = [position for position in file.positions if isinstance(position, FilePos)]
    if paths:
        if stored or len(paths) > 1:
            raise FormatError("an external file has positions in groups as well", code="bad-layout")

        return FileInfo(ext_file_path=paths[0], file_pos_table=[])

    info = FileInfo(file_pos_table=stored)
    if stored:
        item = _item_at(groups, stored[0])
        info.file_size = item.size
        info.wave_data_file_size = item.wave_data_size

    return info


def _item_at(groups: list[GroupInfo], position: FilePos) -> GroupItemInfo:
    if position.group_id >= len(groups):
        raise FormatError(
            f"a file is stored in group {position.group_id}, but there are only {len(groups)}", code="bad-reference"
        )

    items = groups[position.group_id].items
    if position.index >= len(items):
        raise FormatError(
            f"file position {position.index} is outside the group of {len(items)} items", code="bad-reference"
        )

    return items[position.index]


def to_beta_info(rsar: "Rsar", groups: list[GroupInfo]) -> BetaInfo:
    version = rsar.version
    sounds = [_to_beta_sound(sound, version) for sound in rsar.sounds]
    params = []
    if SOUND_3D_PARAMS.available_in(version):
        params = [_to_beta_3d_param(sound, version) for sound in rsar.sounds]

    banks = [converted(bank, _BetaBankInfo) for bank in rsar.banks]
    players = [converted(player, _BetaPlayerInfo) for player in rsar.players]
    files = [_to_beta_file(file, version) for file in rsar.files]
    beta_groups = [_to_beta_group(group, version) for group in groups]
    sound_table = _BetaSoundTable(sounds, params)
    return BetaInfo(sound_table, banks, players, files, beta_groups)


def _to_beta_sound(sound: SoundCommonInfo, version: Version) -> _BetaSoundInfo:
    for cls, name, feature in _UNSTORED_SOUND_FIELDS:
        item = sound if cls is SoundCommonInfo else sound.sound_info
        if isinstance(item, cls) and not feature.available_in(version):
            check_unstored(item, name, feature, version)

    # Beta sound records combine fields split between common info and kind-specific info in later layouts.
    details = sound.sound_info
    stored_as = _BETA_SOUNDS[details.DATA_TYPE]
    return converted(sound, stored_as, **shared_fields(details, stored_as))


def _to_beta_3d_param(sound: SoundCommonInfo, version: Version) -> _BetaSound3DParam:
    param = sound.param3d
    if param is None:
        raise WriteError(f"soundCommonInfo.param3d is None, but version {version} stores 3D parameters for every sound")

    return converted(param, _BetaSound3DParam)


def _to_beta_file(file: FileInfo, version: Version) -> _BetaFileInfo:
    path = file.ext_file_path
    positions: list[FilePos | str] = list(file.file_pos_table or [])
    if path is None:
        return _BetaFileInfo(positions)

    if not EXTERNAL_FILES.available_in(version):
        raise unstored_error("FileInfo.ext_file_path", EXTERNAL_FILES, version)

    if positions:
        raise WriteError(f"version {version} can't store an external file in a group as well")

    return _BetaFileInfo([path])


def _to_beta_group(group: GroupInfo, version: Version) -> BetaGroupInfo:
    if group.ext_file_path is not None:
        raise unstored_error("GroupInfo.ext_file_path", EXTERNAL_GROUPS, version)

    items = [converted(item, _BetaGroupItemInfo) for item in group.items]
    return converted(group, BetaGroupInfo, items=items)
