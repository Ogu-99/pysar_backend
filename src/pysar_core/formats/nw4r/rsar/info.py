"""Define Wii archive playback and file-placement records.

INFO records connect sounds and banks to stored files. Feature ranges select the fields available in each RSAR
version. The archive module owns block layout and delegates beta records to beta.
"""

from dataclasses import field, replace
from typing import Annotated, ClassVar

from pysar_core.binary.structs import (
    Kind,
    Number,
    Padding,
    ReadContext,
    Reserved,
    Struct,
    WriteContext,
    cstring,
    offset_of,
    s32,
    u8,
    u16,
    u32,
)
from pysar_core.errors import FormatError, WriteError
from pysar_core.formats.nw4r.fields import OptionalRef, Ref, Table
from pysar_core.formats.nw4r.references import DataRef
from pysar_core.formats.nw4r.rsar.versions import ACTOR_PLAYERS, SOUND_COMMON_INFO_TABLE, USER_PARAMS
from pysar_core.formats.string_trie import NONE
from pysar_core.versions import Version

NO_STRING = NONE

SOUND_TYPE_INVALID = 0
SOUND_TYPE_SEQ = 1
SOUND_TYPE_STRM = 2
SOUND_TYPE_WAVE = 3

PAN_MODE_DUAL = 0
PAN_CURVE_SQRT = 0

TRACKS_FROM_SEQUENCE = 0
CHANNELS_FROM_STREAM = 0


class CompactPath(str):
    __slots__ = ()


class _FilePath(Kind):
    @property
    def alignment(self) -> int:
        return 1

    def read(self, context: ReadContext, offset: int) -> tuple[str, int]:
        path = context.reader.cstring_at(offset)
        end = offset + len(path)

        # Compact paths share their terminator position with the following table.
        table = context.struct_start + offset_of(FileInfo, "file_pos_table")
        table_ref = DataRef.read(context.reader, table)
        table_offset = table_ref.resolve(context.required_base, source_offset=table)
        if len(path) % 4 == 0 and table_offset == end:
            return CompactPath(path), end

        return path, end + 1

    def write(self, context: WriteContext, value: str) -> None:
        if not isinstance(value, CompactPath):
            context.writer.cstring(value)
            return

        try:
            encoded = value.encode("ascii")
        except UnicodeEncodeError as error:
            raise WriteError(f"external file path {value!r} is not ASCII") from error

        if b"\0" in encoded:
            raise WriteError(f"external file path {value!r} contains a zero byte")

        context.writer.write(encoded)


class _SoundType(Number):
    is_field = False

    def __init__(self) -> None:
        super().__init__("B")

    def decode(self, context: ReadContext, values: tuple[int, ...], offset: int) -> int:
        (sound_type,) = values
        if not context.stores("sound_info"):
            if sound_type != SOUND_TYPE_INVALID:
                raise FormatError(
                    f"sound type {sound_type} belongs in the sound table for version {context.version}",
                    offset=offset,
                    code="bad-layout",
                )

            return sound_type

        sound_info = offset_of(SoundCommonInfo, "sound_info", context.version)
        reference = DataRef.read(context.reader, context.struct_start + sound_info)
        info_type = reference.data_type
        if info_type != sound_type:
            raise FormatError(
                f"a sound of type {sound_type} has info of type {info_type}", offset=offset, code="bad-value"
            )

        return sound_type

    def encode(self, context: WriteContext, value: None, offset: int) -> tuple[int]:
        if not context.stores("sound_info"):
            return (SOUND_TYPE_INVALID,)

        return (context.field("sound_info").DATA_TYPE,)


FilePath = Annotated[str, _FilePath()]


class Sound3DParam(Struct, size=0x0C):
    flags: u32 = 0
    decay_curve: u8 = 1
    decay_ratio: u8 = 0
    doppler_factor: u8 = 0
    padding = Padding(5)


class SeqSoundInfo(Struct, size=0x14):
    DATA_TYPE: ClassVar[int] = SOUND_TYPE_SEQ

    data_offset: u32 = 0
    bank_id: u32 = 0
    alloc_track: u32 = 1
    channel_priority: u8 = 64
    release_priority_fix: u8 = 0
    padding = Padding(6)


class StrmSoundInfo(Struct, size=0x0C):
    DATA_TYPE: ClassVar[int] = SOUND_TYPE_STRM

    start_position: u32 = 0
    alloc_channel_count: u16 = 2
    alloc_track_flag: u16 = 1
    padding = Padding(4)


class WaveSoundInfo(Struct, size=0x10):
    DATA_TYPE: ClassVar[int] = SOUND_TYPE_WAVE

    sub_no: s32 = 0
    alloc_track: u32 = 1
    channel_priority: u8 = 64
    release_priority_fix: u8 = 0
    padding = Padding(6)


SoundInfo = SeqSoundInfo | StrmSoundInfo | WaveSoundInfo

_SoundInfoRef = Annotated[Ref[SoundInfo], SOUND_COMMON_INFO_TABLE]


class SoundCommonInfo(Struct, size=0x2C, place_first=("sound_info",)):
    DATA_TYPE: ClassVar[int] = 0

    string_id: u32 = NO_STRING
    file_id: u32 = 0
    player_id: u32 = 0
    param3d: OptionalRef[Sound3DParam] = None
    volume: u8 = 127
    player_priority: u8 = 64
    sound_type = _SoundType()
    remote_filter: u8 = 0
    sound_info: _SoundInfoRef = field(default_factory=SeqSoundInfo)
    user_param: Annotated[tuple[u32, ...], 2, USER_PARAMS] = (0, 0)
    pan_mode: Annotated[u8, SOUND_COMMON_INFO_TABLE] = PAN_MODE_DUAL
    pan_curve: Annotated[u8, SOUND_COMMON_INFO_TABLE] = PAN_CURVE_SQRT
    actor_player_id: Annotated[u8, ACTOR_PLAYERS] = 0


class _InlineSeqSound(Struct):
    DATA_TYPE: ClassVar[int] = SOUND_TYPE_SEQ

    common: SoundCommonInfo = field(default_factory=SoundCommonInfo)
    padding = Reserved(4)
    sound_info: SeqSoundInfo = field(default_factory=SeqSoundInfo)


class _InlineStrmSound(Struct):
    DATA_TYPE: ClassVar[int] = SOUND_TYPE_STRM

    common: SoundCommonInfo = field(default_factory=SoundCommonInfo)
    padding = Reserved(4)
    sound_info: StrmSoundInfo = field(default_factory=StrmSoundInfo)


class _InlineWaveSound(Struct):
    DATA_TYPE: ClassVar[int] = SOUND_TYPE_WAVE

    common: SoundCommonInfo = field(default_factory=SoundCommonInfo)
    padding = Reserved(4)
    sound_info: WaveSoundInfo = field(default_factory=WaveSoundInfo)


_InlineSound = _InlineSeqSound | _InlineStrmSound | _InlineWaveSound
SoundEntry = SoundCommonInfo | _InlineSound


class BankInfo(Struct, size=0x0C):
    string_id: u32 = NO_STRING
    file_id: u32 = 0
    padding = Padding(4)


class PlayerInfo(Struct, size=0x10):
    string_id: u32 = NO_STRING
    playable_sound_count: u8 = 1
    padding = Padding(3)
    heap_size: u32 = 0
    padding = Padding(4)


class FilePos(Struct, size=0x08):
    group_id: u32 = 0
    index: u32 = 0


class FileInfo(Struct, size=0x1C):
    file_size: u32 = 0
    wave_data_file_size: u32 = 0
    entry_num: s32 = -1
    ext_file_path: OptionalRef[FilePath] = None
    file_pos_table: OptionalRef[Table[Ref[FilePos]]] = None


class GroupItemInfo(Struct, size=0x18):
    file_id: u32 = 0
    offset: u32 = 0
    size: u32 = 0
    wave_data_offset: u32 = 0
    wave_data_size: u32 = 0
    padding = Padding(4)


class GroupInfo(Struct, size=0x28):
    string_id: u32 = NO_STRING
    entry_num: s32 = -1
    ext_file_path: OptionalRef[cstring] = None
    offset: u32 = 0
    size: u32 = 0
    wave_data_offset: u32 = 0
    wave_data_size: u32 = 0
    items: Ref[Table[Ref[GroupItemInfo]]] = field(default_factory=list)


class SoundArchivePlayerInfo(Struct, size=0x14):
    seq_sound_count: u16 = 0
    seq_track_count: u16 = 0
    strm_sound_count: u16 = 0
    strm_track_count: u16 = 0
    strm_channel_count: u16 = 0
    wave_sound_count: u16 = 0
    wave_track_count: u16 = 0
    padding = Padding(6)


class Info(Struct, size=0x30):
    sound_table: Ref[Table[Ref[SoundEntry]]] = field(default_factory=list)
    bank_table: Ref[Table[Ref[BankInfo]]] = field(default_factory=list)
    player_table: Ref[Table[Ref[PlayerInfo]]] = field(default_factory=list)
    file_table: Ref[Table[Ref[FileInfo]]] = field(default_factory=list)
    group_table: Ref[Table[Ref[GroupInfo]]] = field(default_factory=list)
    sound_archive_player_info: Ref[SoundArchivePlayerInfo] = field(default_factory=SoundArchivePlayerInfo)


class GroupTable(Struct):
    entries: Table[DataRef] = field(default_factory=list)


def from_sound_entry(entry: SoundEntry, version: Version) -> SoundCommonInfo:
    is_common = isinstance(entry, SoundCommonInfo)
    if is_common != SOUND_COMMON_INFO_TABLE.available_in(version):
        raise FormatError(f"a sound has the layout of another version than {version}", code="bad-layout")

    if isinstance(entry, SoundCommonInfo):
        return entry

    return replace(entry.common, sound_info=entry.sound_info)


def to_sound_entry(sound: SoundCommonInfo, version: Version) -> SoundEntry:
    if SOUND_COMMON_INFO_TABLE.available_in(version):
        return sound

    details = sound.sound_info
    common = replace(sound, sound_info=SeqSoundInfo(), pan_mode=PAN_MODE_DUAL, pan_curve=PAN_CURVE_SQRT)
    if isinstance(details, SeqSoundInfo):
        return _InlineSeqSound(common, details)

    if isinstance(details, StrmSoundInfo):
        return _InlineStrmSound(common, details)

    return _InlineWaveSound(common, details)
