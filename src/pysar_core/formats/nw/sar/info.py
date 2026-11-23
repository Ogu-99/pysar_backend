"""Define NintendoWare sound-archive item records.

INFO tables connect sounds to their banks and files. Optional settings vary by archive version.
The archive module reads and writes these records through the binary layout system.
"""

import struct
from dataclasses import field, replace
from typing import Annotated, Any, ClassVar

from pysar_core.binary import BinaryReader
from pysar_core.binary.structs import (
    Kind,
    Padding,
    ReadContext,
    Reserved,
    Struct,
    StructKind,
    WriteContext,
    bool8,
    cstring,
    f32,
    offset_of,
    size_of,
    u8,
    u16,
    u32,
)
from pysar_core.errors import FormatError
from pysar_core.formats.nw.common import (
    AUX_BUSES,
    INVALID_ID,
    OPTION_SIZE,
    TABLE_COUNT_SIZE,
    U32_SIZE,
    ElementType,
    Reference,
    SizedReference,
    of_platform,
)
from pysar_core.formats.nw.fields import REFERENCE_SIZE, OptionalRef, Options, Ref, RefTable, Table
from pysar_core.formats.nw.sar.versions import (
    FILE_GROUPS,
    FULL_STREAM_SOUND_INFO,
    PREFETCH_FILE_IDS,
    REMOTE_FILTER,
    STREAM_SOUND_OPTIONS,
    STREAM_SOUND_TRACKS,
    THIRD_AUX_BUS,
)
from pysar_core.formats.nw.stm import SURROUND_MODE_NORMAL
from pysar_core.platform import Platform
from pysar_core.versions import Version

OPTION_STRING_ID = 0

SOUND_OPTION_PAN = 1
SOUND_OPTION_PLAYER = 2
SOUND_OPTION_3D = 8
SOUND_OPTION_RVL = 16
SOUND_OPTION_CTR = 17
SOUND_OPTION_USER_PARAMS = (31, 30, 29, 28)
CTR_FRONT_BYPASS = 1 << 0
REPEATED_SOUND_OPTIONS = (SOUND_OPTION_RVL, SOUND_OPTION_CTR)

SEQUENCE_OPTION_START_OFFSET = 0
SEQUENCE_OPTION_PRIORITY = 1
WAVE_SOUND_OPTION_PRIORITY = 0
WAVE_SOUND_OPTION_SENDS = 8

SENDS_HEADER_FORMAT = "BB"
SENDS_HEADER_SIZE = struct.calcsize("<" + SENDS_HEADER_FORMAT)
STREAM_SOUND_OPTION_TYPE = 0
STREAM_SOUND_OPTION_LOOP_START = 1
STREAM_SOUND_OPTION_LOOP_END = 2
WAVE_ARCHIVE_OPTION_WAVE_COUNT = 1
PLAYER_OPTION_HEAP_SIZE = 1


class IdTable(Struct):
    TYPE: ClassVar[int] = ElementType.TABLE_EMBEDDING

    ids: Table[u32] = field(default_factory=list)


class Sound3DInfo(Struct):
    flags: u32 = 0
    decay_ratio: f32 = 0.0
    decay_curve: u8 = 1
    doppler_factor: u8 = 0
    padding = Padding(2)
    options: Options = field(default_factory=dict)


_SOUND_3D = StructKind(Sound3DInfo)


class _SoundExtras(Kind):
    def read(self, context: ReadContext, offset: int) -> tuple[Any, int]:
        options = context.field("options")
        if SOUND_OPTION_3D not in options:
            return None, offset + _repeated_size(options)

        start = context.struct_start + options[SOUND_OPTION_3D]
        sound_3d, end = context.read_with_end(_SOUND_3D, start)
        return sound_3d, end + _repeated_size(options)

    def write(self, context: WriteContext, value: Any) -> None:
        options = context.field("options")
        if value is not None:
            context.write_inline(_SOUND_3D, value)

        for bit in REPEATED_SOUND_OPTIONS:
            if bit in options:
                context.writer.u32(options[bit])


def _repeated_size(options: dict[int, int]) -> int:
    return OPTION_SIZE * sum(bit in options for bit in REPEATED_SOUND_OPTIONS)


class SendValue(Struct):
    TYPE: ClassVar[int] = ElementType.SAR_SEND_INFO

    main_send: u8 = 127
    fx_send_a: u8 = 0
    fx_send_b: u8 = 0
    fx_send_c: Annotated[u8, THIRD_AUX_BUS] = 0
    padding = Padding(1, when_feature_absent=THIRD_AUX_BUS)
    padding = Reserved(4, when_feature_present=THIRD_AUX_BUS)

    def fx_sends(self, platform: Platform) -> list[int]:
        sends = [self.fx_send_a, self.fx_send_b, self.fx_send_c]
        return sends[: of_platform(AUX_BUSES, platform)]


class _ChannelIndices(Kind):
    def read(self, context: ReadContext, offset: int) -> tuple[Any, int]:
        reader = context.reader
        count = reader.u32_at(offset)
        indices = list(reader.bytes_at(offset + TABLE_COUNT_SIZE, count))
        return indices, offset + TABLE_COUNT_SIZE + _padded_bytes(count)

    def write(self, context: WriteContext, value: Any) -> None:
        writer = context.writer
        writer.u32(len(value))
        writer.pack(f"{len(value)}B", *value)
        writer.write(bytes(_padded_bytes(len(value)) - len(value)))


def _padded_bytes(count: int) -> int:
    return count + U32_SIZE - count % U32_SIZE


class ChannelIndexTable(Struct):
    TYPE: ClassVar[int] = ElementType.TABLE_EMBEDDING

    indices: Annotated[list[int], _ChannelIndices()] = field(default_factory=list)


class StreamTrackInfo(Struct, size=0x18):
    TYPE: ClassVar[int] = ElementType.SAR_STREAM_TRACK_INFO

    volume: u8 = 127
    pan: u8 = 64
    span: u8 = 0
    surround_mode: u8 = SURROUND_MODE_NORMAL
    channels: Ref[ChannelIndexTable] = field(default_factory=ChannelIndexTable)
    sends: Annotated[Ref[SendValue], FULL_STREAM_SOUND_INFO] = field(default_factory=SendValue)
    lpf_freq: Annotated[u8, FULL_STREAM_SOUND_INFO] = 64
    biquad_type: Annotated[u8, FULL_STREAM_SOUND_INFO] = 0
    biquad_value: Annotated[u8, FULL_STREAM_SOUND_INFO] = 0
    padding = Padding(1, when_feature_present=FULL_STREAM_SOUND_INFO)


class StreamTrackTable(Struct):
    TYPE: ClassVar[int] = ElementType.TABLE_REFERENCE

    tracks: RefTable[StreamTrackInfo] = field(default_factory=list)


class StreamSoundExtension(Struct, size=0xC):
    TYPE: ClassVar[int] = ElementType.SAR_STREAM_EXTENSION_INFO

    type_info: u32 = 0
    loop_start: u32 = 0
    loop_end: u32 = 0


class StreamSoundInfo(Struct):
    TYPE: ClassVar[int] = ElementType.SAR_STREAM_SOUND_INFO

    allocate_track_flags: u16 = 1
    allocate_channel_count: u16 = 0
    tracks: Annotated[Ref[StreamTrackTable], STREAM_SOUND_TRACKS] = field(default_factory=StreamTrackTable)
    options: Annotated[Options, STREAM_SOUND_OPTIONS] = field(default_factory=dict)
    pitch: Annotated[f32, FULL_STREAM_SOUND_INFO] = 1.0
    sends: Annotated[Ref[SendValue], FULL_STREAM_SOUND_INFO] = field(default_factory=SendValue)
    extension: Annotated[OptionalRef[StreamSoundExtension], FULL_STREAM_SOUND_INFO] = None
    prefetch_file_id: Annotated[u32, PREFETCH_FILE_IDS] = INVALID_ID


class _WaveSoundSends(Kind):
    def read(self, context: ReadContext, offset: int) -> tuple[Any, int]:
        options = context.field("options")
        if WAVE_SOUND_OPTION_SENDS not in options:
            return None, offset

        reader = context.reader
        start = context.struct_start + options[WAVE_SOUND_OPTION_SENDS]
        main_send, count = reader.unpack_at(start, SENDS_HEADER_FORMAT)
        fx_sends = reader.bytes_at(start + SENDS_HEADER_SIZE, count)
        return [main_send, *fx_sends], start + _sends_size(count)

    def write(self, context: WriteContext, value: Any) -> None:
        if value is None:
            return

        main_send, *fx_sends = value
        writer = context.writer
        start = writer.pos
        writer.pack(SENDS_HEADER_FORMAT, main_send, len(fx_sends))
        writer.write(bytes(fx_sends))
        writer.write(bytes(start + _sends_size(len(fx_sends)) - writer.pos))


def _sends_size(count: int) -> int:
    return _padded_bytes(SENDS_HEADER_SIZE + count)


class WaveSoundInfo(Struct):
    TYPE: ClassVar[int] = ElementType.SAR_WAVE_SOUND_INFO

    index: u32 = 0
    allocate_track_count: u32 = 1
    options: Options = field(default_factory=dict)

    sends: Annotated[list[int] | None, _WaveSoundSends()] = None


class SequenceSoundInfo(Struct):
    TYPE: ClassVar[int] = ElementType.SAR_SEQUENCE_SOUND_INFO

    banks: Ref[IdTable] = field(default_factory=IdTable)
    allocate_track_flags: u32 = 1
    options: Options = field(default_factory=dict)


SoundDetail = StreamSoundInfo | WaveSoundInfo | SequenceSoundInfo


class SoundInfo(Struct):
    TYPE: ClassVar[int] = ElementType.SAR_SOUND_INFO

    file_id: u32 = 0
    player_id: u32 = INVALID_ID
    volume: u8 = 100
    remote_filter: Annotated[u8, REMOTE_FILTER] = 0
    padding = Padding(1, when_feature_absent=REMOTE_FILTER)
    padding = Padding(2)
    detail: Ref[SoundDetail] = field(default_factory=SequenceSoundInfo)
    options: Options = field(default_factory=dict)
    sound_3d: Annotated[Sound3DInfo | None, _SoundExtras()] = None


class WaveSoundGroupInfo(Struct):
    TYPE: ClassVar[int] = ElementType.SAR_WAVE_SOUND_GROUP_INFO

    wave_archives: Ref[IdTable] = field(default_factory=IdTable)
    options: Options = field(default_factory=dict)


class SoundGroupInfo(Struct):
    TYPE: ClassVar[int] = ElementType.SAR_SOUND_GROUP_INFO

    start_id: u32 = INVALID_ID
    end_id: u32 = INVALID_ID
    files: Ref[IdTable] = field(default_factory=IdTable)
    # Sequence sound sets have no wave-archive table.
    wave_sounds: OptionalRef[WaveSoundGroupInfo] = None
    options: Options = field(default_factory=dict)


class BankInfo(Struct):
    TYPE: ClassVar[int] = ElementType.SAR_BANK_INFO

    file_id: u32 = 0
    wave_archives: Ref[IdTable] = field(default_factory=IdTable)
    options: Options = field(default_factory=dict)


class WaveArchiveInfo(Struct):
    TYPE: ClassVar[int] = ElementType.SAR_WAVE_ARCHIVE_INFO

    file_id: u32 = 0
    load_individually: bool8 = False
    padding = Padding(3)
    options: Options = field(default_factory=dict)


class GroupInfo(Struct):
    TYPE: ClassVar[int] = ElementType.SAR_GROUP_INFO

    file_id: u32 = 0
    options: Options = field(default_factory=dict)


class PlayerInfo(Struct):
    TYPE: ClassVar[int] = ElementType.SAR_PLAYER_INFO

    playable_sound_count: u32 = 1
    options: Options = field(default_factory=dict)


class InternalFileInfo(Struct):
    TYPE: ClassVar[int] = ElementType.SAR_INTERNAL_FILE_INFO

    location: SizedReference = field(default_factory=SizedReference)
    # None when a file leaves out the table. Saving lists the groups again.
    groups: Annotated[OptionalRef[IdTable], FILE_GROUPS] = field(default_factory=IdTable)


class ExternalFileInfo(Struct):
    TYPE: ClassVar[int] = ElementType.SAR_EXTERNAL_FILE_INFO

    path: cstring = ""


class FileInfo(Struct):
    TYPE: ClassVar[int] = ElementType.SAR_FILE_INFO

    location: OptionalRef[InternalFileInfo | ExternalFileInfo] = None
    options: Options = field(default_factory=dict)


class SoundArchivePlayerInfo(Struct):
    TYPE: ClassVar[int] = ElementType.SAR_SOUND_ARCHIVE_PLAYER_INFO

    sequence_sound_count: u16 = 0
    sequence_track_count: u16 = 0
    stream_sound_count: u16 = 0
    stream_track_count: u16 = 0
    stream_channel_count: u16 = 0
    wave_sound_count: u16 = 0
    wave_track_count: u16 = 0
    stream_buffer_times: u8 = 0
    # nn::atk loads wave archives as advanced wave sounds when it's set. Super Mario Odyssey leaves it 0.
    advanced_wave_sounds: u8 = 0
    options: Options = field(default_factory=dict)


class SoundTable(Struct):
    TYPE: ClassVar[int] = ElementType.SAR_SOUND_TABLE

    items: RefTable[SoundInfo] = field(default_factory=list)


class SoundGroupTable(Struct):
    TYPE: ClassVar[int] = ElementType.SAR_SOUND_GROUP_TABLE

    items: RefTable[SoundGroupInfo] = field(default_factory=list)


class BankTable(Struct):
    TYPE: ClassVar[int] = ElementType.SAR_BANK_TABLE

    items: RefTable[BankInfo] = field(default_factory=list)


class WaveArchiveTable(Struct):
    TYPE: ClassVar[int] = ElementType.SAR_WAVE_ARCHIVE_TABLE

    items: RefTable[WaveArchiveInfo] = field(default_factory=list)


class GroupTable(Struct):
    TYPE: ClassVar[int] = ElementType.SAR_GROUP_TABLE

    items: RefTable[GroupInfo] = field(default_factory=list)


class PlayerTable(Struct):
    TYPE: ClassVar[int] = ElementType.SAR_PLAYER_TABLE

    items: RefTable[PlayerInfo] = field(default_factory=list)


class FileTable(Struct):
    TYPE: ClassVar[int] = ElementType.SAR_FILE_TABLE

    items: RefTable[FileInfo] = field(default_factory=list)


class InfoBlock(Struct):
    sounds: Ref[SoundTable] = field(default_factory=SoundTable)
    sound_groups: Ref[SoundGroupTable] = field(default_factory=SoundGroupTable)
    banks: Ref[BankTable] = field(default_factory=BankTable)
    wave_archives: Ref[WaveArchiveTable] = field(default_factory=WaveArchiveTable)
    groups: Ref[GroupTable] = field(default_factory=GroupTable)
    players: Ref[PlayerTable] = field(default_factory=PlayerTable)
    files: Ref[FileTable] = field(default_factory=FileTable)
    player_info: Ref[SoundArchivePlayerInfo] = field(default_factory=SoundArchivePlayerInfo)


def has_prefetch_room(reader: BinaryReader, body: int, version: Version) -> bool:
    if PREFETCH_FILE_IDS.available_in(version):
        return False

    if not FULL_STREAM_SOUND_INFO.available_in(version):
        return False

    names = ("tracks", "sends", "extension")
    reference_fields = [offset_of(StreamSoundInfo, name, version) for name in names]
    sounds = Reference.read(reader, body).target(body)
    detail_field = offset_of(SoundInfo, "detail", version)
    for index in range(reader.u32_at(sounds)):
        entry = sounds + TABLE_COUNT_SIZE + index * REFERENCE_SIZE
        sound = Reference.read(reader, entry).target(sounds)
        detail = Reference.read(reader, sound + detail_field)
        if detail.type_id != ElementType.SAR_STREAM_SOUND_INFO:
            continue

        info = detail.target(sound)
        targets = [Reference.read(reader, info + field_offset).resolve(info) for field_offset in reference_fields]
        following = [target for target in targets if target is not None]
        if not following:
            raise FormatError("a stream sound refers to nothing", offset=info, code="bad-offset")

        return min(following) - info > size_of(StreamSoundInfo, version)

    return False


def with_pointed_options(info: InfoBlock, version: Version) -> InfoBlock:
    sound_fields = offset_of(SoundInfo, "options", version)
    wave_sound_fields = offset_of(WaveSoundInfo, "options")
    sounds = []
    for sound in info.sounds.items:
        detail = sound.detail
        if isinstance(detail, WaveSoundInfo):
            bit, sends = WAVE_SOUND_OPTION_SENDS, detail.sends
            detail_options = _pointed(detail.options, bit, sends, wave_sound_fields)
            if detail_options != detail.options:
                detail = replace(detail, options=detail_options)

        options = _pointed(sound.options, SOUND_OPTION_3D, sound.sound_3d, sound_fields)
        if options != sound.options or detail is not sound.detail:
            sound = replace(sound, options=options, detail=detail)

        sounds.append(sound)

    return replace(info, sounds=replace(info.sounds, items=sounds))


def _pointed(options: dict[int, int], bit: int, value: object, fields_size: int) -> dict[int, int]:
    pointed = dict(options)
    if value is None:
        pointed.pop(bit, None)
        return pointed

    # Offsets are based on the payload following the optional-value mask and values.
    count = len(pointed.keys() | {bit})
    pointed[bit] = fields_size + OPTION_SIZE + OPTION_SIZE * count
    return pointed
