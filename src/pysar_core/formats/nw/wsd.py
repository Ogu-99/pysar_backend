"""Read and write NintendoWare wave-sound collections.

read() loads wave IDs and playback entries with their note records. write() rebuilds the collection tables.
The entries refer to companion wave archives rather than containing sample bytes.
"""

import enum
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import ClassVar, TypeVar

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, Slot
from pysar_core.binary.structs import Count, Reserved, Struct, f32, offset_of, u8, u32
from pysar_core.errors import WriteError
from pysar_core.formats.nw.common import (
    AUX_BUSES,
    SHARED_AUX_BUSES,
    ElementType,
    FileHeader,
    Reference,
    block_body,
    check_block_types,
    check_padding,
    check_unstored,
    float_of,
    of_platform,
    options_of,
    packed_value,
    pan_of,
    point_reference,
    raw_of,
    read_bit_flags,
    read_reference_table,
    reserve_reference,
    unpack_bytes,
    write_bit_flags,
    write_block,
    write_file_header,
)
from pysar_core.formats.nw.notes import (
    AdshrCurve,
    NoteOption,
    WaveId,
    WaveIdIndex,
    WaveIdTable,
    note_setting_values,
    read_envelope,
    read_note_settings,
    read_note_start,
    write_envelope,
    write_note_start,
)
from pysar_core.platform import Family, Platform
from pysar_core.versions import Feature, Version, VersionRange, by_platform, family_versions

KIND = "WSD"
PLATFORM_VERSIONS = by_platform(
    {
        Family.CTR: VersionRange(Version(1, 0), Version(1, 0, 1)),
        Family.CAFE: VersionRange(Version(0, 1), Version(0, 1, 1)),
    }
)
VERSIONS = family_versions(PLATFORM_VERSIONS)


FILTERS = Feature("the filters of wave sounds", since={Family.CTR: Version(1, 0, 1), Family.CAFE: Version(0, 1, 1)})

BLOCK_TYPES = (ElementType.WAR_INFO_BLOCK,)

SEND_VALUE_SIZE = 8
MAX_FX_SENDS = SEND_VALUE_SIZE - 2

NOTE_EVENTS_REFERENCE_TYPE = 0x0000


class WaveSoundInfoOption(enum.IntEnum):
    PAN = 0
    PITCH = 1
    FILTER = 2
    SEND = 8
    ENVELOPE = 9


class NoteInfoOption(enum.IntEnum):
    KEY = NoteOption.KEY.value
    VOLUME = NoteOption.VOLUME.value
    PAN = NoteOption.PAN.value
    PITCH = NoteOption.PITCH.value
    SEND = 8
    ENVELOPE = 9


INFO_OPTIONS = frozenset(
    {WaveSoundInfoOption.PAN, WaveSoundInfoOption.PITCH, WaveSoundInfoOption.SEND, WaveSoundInfoOption.ENVELOPE}
)

WAVE_SOUND_INFO_FIELDS = {
    WaveSoundInfoOption.PAN: ("pan", "surround_pan"),
    WaveSoundInfoOption.PITCH: ("pitch",),
    WaveSoundInfoOption.FILTER: ("lpf_freq", "biquad_type", "biquad_value"),
    WaveSoundInfoOption.SEND: ("main_send", "fx_send"),
    WaveSoundInfoOption.ENVELOPE: ("adshr_curve",),
}

NOTE_INFO_FIELDS = {
    NoteInfoOption.KEY: ("original_key",),
    NoteInfoOption.VOLUME: ("volume",),
    NoteInfoOption.PAN: ("pan", "surround_pan"),
    NoteInfoOption.PITCH: ("pitch",),
    NoteInfoOption.SEND: ("main_send", "fx_send"),
    NoteInfoOption.ENVELOPE: ("adshr_curve",),
}


def _no_fx_sends() -> list[int]:
    return [0] * SHARED_AUX_BUSES


class NoteEvent(Struct, size=0x10):
    TYPE: ClassVar[int] = ElementType.WSD_NOTE_EVENT

    position: f32 = 0.0
    length: f32 = 0.0

    note_index: u32 = 0
    padding = Reserved(4)


class _InfoBlockBody(Struct, size=0x10):
    wave_id_table: Reference = field(default_factory=Reference)
    wave_sound_data_reference_table: Reference = field(default_factory=Reference)


class _WaveSoundData(Struct, size=0x18):
    wave_sound_info: Reference = field(default_factory=Reference)
    track_info_reference_table: Reference = field(default_factory=Reference)
    note_info_reference_table: Reference = field(default_factory=Reference)


class _SendValue(Struct):
    main_send: u8 = 127
    count = Count(u8, "fx_send")
    fx_send: list[u8] = field(default_factory=_no_fx_sends)


@dataclass(slots=True)
class WaveSoundInfo:
    TYPE: ClassVar[int] = ElementType.WSD_WAVE_SOUND_INFO

    pan: int = 64
    surround_pan: int = 0
    pitch: float = 1.0
    lpf_freq: int = 64
    biquad_type: int = 0
    biquad_value: int = 0
    main_send: int = 127
    fx_send: list[int] = field(default_factory=_no_fx_sends)
    adshr_curve: AdshrCurve = field(default_factory=AdshrCurve)
    options: frozenset[WaveSoundInfoOption] = INFO_OPTIONS


@dataclass(slots=True)
class TrackInfo:
    TYPE: ClassVar[int] = ElementType.WSD_TRACK_INFO

    note_events: list[NoteEvent] = field(default_factory=list)


@dataclass(slots=True)
class NoteInfo:
    TYPE: ClassVar[int] = ElementType.WSD_NOTE_INFO

    wave_id: WaveId = field(default_factory=WaveId)
    original_key: int = 64
    volume: int = 96
    pan: int = 64
    surround_pan: int = 0
    pitch: float = 1.0
    main_send: int = 127
    fx_send: list[int] = field(default_factory=_no_fx_sends)
    adshr_curve: AdshrCurve = field(default_factory=AdshrCurve)
    options: frozenset[NoteInfoOption] = frozenset()


@dataclass(slots=True)
class WaveSound:
    TYPE: ClassVar[int] = ElementType.WSD_WAVE_SOUND_DATA

    info: WaveSoundInfo = field(default_factory=WaveSoundInfo)
    tracks: list[TrackInfo] = field(default_factory=list)
    # Playback uses only the first note's wave even when later notes reference others.
    notes: list[NoteInfo] = field(default_factory=list)


@dataclass(slots=True)
class Layout:
    wave_ids: list[WaveId] = field(default_factory=list)


@dataclass(slots=True)
class WaveSoundSet:
    wave_sounds: list[WaveSound] = field(default_factory=list)
    platform: Platform = Platform.THREE_DS
    version: Version = VERSIONS[Family.CTR].newest
    layout: Layout = field(default_factory=Layout)


def single_note_wave_sound(wave_id: WaveId, platform: Platform = Platform.THREE_DS) -> WaveSound:
    info = WaveSoundInfo(fx_send=[0] * of_platform(AUX_BUSES, platform))
    notes = [NoteInfo(wave_id)]
    return WaveSound(info, tracks=[TrackInfo([NoteEvent()])], notes=notes)


def read(data: Buffer) -> WaveSoundSet:
    reader = BinaryReader(data)
    header = FileHeader.read(reader, KIND)
    header.require_version(PLATFORM_VERSIONS)
    check_block_types(header, BLOCK_TYPES)
    block = header.require_block(ElementType.WAR_INFO_BLOCK)

    reader = block_body(reader, block, "INFO")
    body = 0
    info = _InfoBlockBody.read(reader, body)
    wave_ids = WaveIdTable.read(reader, info.wave_id_table.target(body))
    table = info.wave_sound_data_reference_table.target(body)
    entry_reader = _Reader(reader, wave_ids)
    starts = entry_reader.items(table, WaveSound.TYPE)
    wave_sounds = [entry_reader.wave_sound(start) for start in starts]
    wave_sound_set = WaveSoundSet(wave_sounds, header.platform, header.version)

    if wave_ids_of(wave_sound_set).table != wave_ids.wave_ids:
        wave_sound_set.layout.wave_ids = wave_ids.wave_ids

    return wave_sound_set


class _Reader:
    def __init__(self, reader: BinaryReader, wave_ids: WaveIdTable) -> None:
        self.reader = reader
        self.wave_ids = wave_ids

    def items(self, table: int, type_id: int) -> list[int]:
        return [reference.target(table, type_id) for reference in read_reference_table(self.reader, table)]

    def wave_sound(self, offset: int) -> WaveSound:
        stored = _WaveSoundData.read(self.reader, offset)
        info = stored.wave_sound_info.target(offset, WaveSoundInfo.TYPE)
        tracks = stored.track_info_reference_table.target(offset)
        notes = stored.note_info_reference_table.target(offset)
        return WaveSound(
            self._info(info),
            [self._track(start) for start in self.items(tracks, TrackInfo.TYPE)],
            [self._note(start) for start in self.items(notes, NoteInfo.TYPE)],
        )

    def _info(self, offset: int) -> WaveSoundInfo:
        values = read_bit_flags(self.reader, offset)
        info = WaveSoundInfo(options=options_of(WaveSoundInfoOption, values, offset))

        if WaveSoundInfoOption.PAN in values:
            info.pan, info.surround_pan = pan_of(values[WaveSoundInfoOption.PAN])

        if WaveSoundInfoOption.PITCH in values:
            info.pitch = float_of(values[WaveSoundInfoOption.PITCH])

        if WaveSoundInfoOption.FILTER in values:
            filter_value = unpack_bytes(values[WaveSoundInfoOption.FILTER])
            info.lpf_freq, info.biquad_type, info.biquad_value, _ = filter_value

        send = values.get(WaveSoundInfoOption.SEND)
        envelope = values.get(WaveSoundInfoOption.ENVELOPE)
        self._sends_and_envelope(info, offset, send, envelope)
        return info

    def _track(self, offset: int) -> TrackInfo:
        events = Reference.read(self.reader, offset).target(offset)
        starts = self.items(events, NoteEvent.TYPE)
        return TrackInfo([NoteEvent.read(self.reader, start) for start in starts])

    def _note(self, offset: int) -> NoteInfo:
        wave_id, values = read_note_start(self.reader, offset, self.wave_ids)
        note = NoteInfo(wave_id, options=options_of(NoteInfoOption, values, offset))

        read_note_settings(note, values)
        send = values.get(NoteInfoOption.SEND)
        envelope = values.get(NoteInfoOption.ENVELOPE)
        self._sends_and_envelope(note, offset, send, envelope)
        return note

    def _sends_and_envelope(
        self, item: WaveSoundInfo | NoteInfo, offset: int, send: int | None, envelope: int | None
    ) -> None:
        if send is not None:
            start = offset + send
            sends = _SendValue.read(self.reader, start)
            end = start + offset_of(_SendValue, "fx_send") + len(sends.fx_send)
            check_padding(self.reader, end, start + SEND_VALUE_SIZE)
            item.main_send, item.fx_send = sends.main_send, sends.fx_send

        if envelope is not None:
            item.adshr_curve = read_envelope(self.reader, offset + envelope)


def write(wave_sound_set: WaveSoundSet) -> bytes:
    platform, version = wave_sound_set.platform, wave_sound_set.version
    writer = BinaryWriter(platform.byte_order)
    header = write_file_header(writer, platform, KIND, version, len(BLOCK_TYPES))
    slots = dict(zip(BLOCK_TYPES, header.blocks, strict=True))

    with write_block(writer, slots, ElementType.WAR_INFO_BLOCK, "INFO", padded=False):
        body = writer.pos
        wave_id_slot = reserve_reference(writer)
        table_slot = reserve_reference(writer)

        wave_ids = wave_ids_of(wave_sound_set)
        point_reference(writer, wave_id_slot, ElementType.TABLE_EMBEDDING, body)
        WaveIdTable(wave_ids.table).write(writer)

        point_reference(writer, table_slot, ElementType.TABLE_REFERENCE, body)
        entry_writer = _Writer(writer, wave_ids)
        wave_sounds = wave_sound_set.wave_sounds
        entry_writer.table(wave_sounds, WaveSound.TYPE, entry_writer.wave_sound)

    writer.fill(header.file_size, writer.pos)
    return writer.getvalue()


T = TypeVar("T")


class _Writer:
    def __init__(self, writer: BinaryWriter, wave_ids: WaveIdIndex) -> None:
        self.writer = writer
        self.wave_ids = wave_ids

    def table(self, items: list[T], type_id: int, write_item: Callable[[T], None]) -> None:
        writer = self.writer
        table = writer.pos
        writer.u32(len(items))
        slots = [reserve_reference(writer) for _ in items]
        for slot, item in zip(slots, items, strict=True):
            point_reference(writer, slot, type_id, table)
            write_item(item)

    def wave_sound(self, wave_sound: WaveSound) -> None:
        writer = self.writer
        start = writer.pos
        info_slot = reserve_reference(writer)
        tracks_slot = reserve_reference(writer)
        notes_slot = reserve_reference(writer)

        point_reference(writer, info_slot, WaveSoundInfo.TYPE, start)
        self._info(wave_sound.info)

        point_reference(writer, tracks_slot, ElementType.TABLE_REFERENCE, start)
        self.table(wave_sound.tracks, TrackInfo.TYPE, self._track)

        point_reference(writer, notes_slot, ElementType.TABLE_REFERENCE, start)
        self.table(wave_sound.notes, NoteInfo.TYPE, self._note)

    def _info(self, info: WaveSoundInfo) -> None:
        check_unstored(info, WAVE_SOUND_INFO_FIELDS)
        filter_value = (info.lpf_freq, info.biquad_type, info.biquad_value)
        values = {
            WaveSoundInfoOption.PAN: packed_value(info.pan, info.surround_pan),
            WaveSoundInfoOption.PITCH: raw_of(info.pitch),
            WaveSoundInfoOption.FILTER: packed_value(*filter_value),
            WaveSoundInfoOption.SEND: 0,
            WaveSoundInfoOption.ENVELOPE: 0,
        }
        stored = {bit: value for bit, value in values.items() if bit in info.options}

        start = self.writer.pos
        slots = write_bit_flags(self.writer, stored)
        send = slots.get(WaveSoundInfoOption.SEND)
        envelope = slots.get(WaveSoundInfoOption.ENVELOPE)
        self._sends_and_envelope(info, start, send, envelope)

    def _track(self, track: TrackInfo) -> None:
        writer = self.writer
        start = writer.pos
        slot = reserve_reference(writer)
        point_reference(writer, slot, NOTE_EVENTS_REFERENCE_TYPE, start)
        self.table(track.note_events, NoteEvent.TYPE, self._note_event)

    def _note_event(self, event: NoteEvent) -> None:
        event.write(self.writer)

    def _note(self, note: NoteInfo) -> None:
        check_unstored(note, NOTE_INFO_FIELDS)
        values = {**note_setting_values(note), NoteInfoOption.SEND: 0, NoteInfoOption.ENVELOPE: 0}
        stored = {bit: value for bit, value in values.items() if bit in note.options}

        start = self.writer.pos
        slots = write_note_start(self.writer, self.wave_ids, note.wave_id, stored)
        send = slots.get(NoteInfoOption.SEND)
        envelope = slots.get(NoteInfoOption.ENVELOPE)
        self._sends_and_envelope(note, start, send, envelope)

    def _sends_and_envelope(
        self, item: WaveSoundInfo | NoteInfo, start: int, send: Slot | None, envelope: Slot | None
    ) -> None:
        writer = self.writer
        if send is not None:
            if len(item.fx_send) > MAX_FX_SENDS:
                raise WriteError(f"a wave sound or note stores at most {MAX_FX_SENDS} effect sends")

            sends = writer.pos
            writer.fill(send, sends - start)
            _SendValue(item.main_send, item.fx_send).write(writer)
            writer.zeros(sends + SEND_VALUE_SIZE - writer.pos)

        if envelope is not None:
            writer.fill(envelope, writer.pos - start)
            write_envelope(writer, item.adshr_curve)


def wave_ids_of(wave_sound_set: WaveSoundSet) -> WaveIdIndex:
    wave_ids = WaveIdIndex(wave_sound_set.layout.wave_ids)
    for wave_sound in wave_sound_set.wave_sounds:
        for note in wave_sound.notes:
            wave_ids.add(note.wave_id)

    return wave_ids
