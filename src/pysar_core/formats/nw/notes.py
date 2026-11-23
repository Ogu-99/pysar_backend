"""Define NintendoWare wave identifiers and note settings.

Bank and wave-sound readers share these binary records. Wave IDs select a companion archive and sample index.
Note settings retain the stored envelope and playback parameters.
"""

import enum
from collections.abc import Iterable, Mapping
from dataclasses import field, replace
from typing import Protocol

from pysar_core.binary import BinaryReader, BinaryWriter, Slot
from pysar_core.binary.structs import Padding, Struct, size_of, u8, u32
from pysar_core.errors import FormatError
from pysar_core.formats.nw.common import (
    B,
    ItemType,
    Reference,
    float_of,
    make_item_id,
    packed_value,
    pan_of,
    raw_of,
    unpack_bytes,
    write_bit_flags,
)
from pysar_core.formats.nw.fields import Options, Table

CURVE_REFERENCE_TYPE = 0x0000


class WaveId(Struct, size=8):
    wave_archive_id: u32 = make_item_id(ItemType.WAVE_ARCHIVE, 0)
    wave_index: u32 = 0


class WaveIdTable(Struct):
    wave_ids: Table[WaveId] = field(default_factory=list)

    def wave_id(self, index: int, offset: int) -> WaveId:
        if index >= len(self.wave_ids):
            raise FormatError(
                f"wave ID index {index} is outside the table of {len(self.wave_ids)} entries",
                offset=offset,
                code="bad-reference",
            )

        return replace(self.wave_ids[index])


class WaveIdIndex:
    def __init__(self, table: Iterable[WaveId] = ()) -> None:
        self.table: list[WaveId] = []
        self._indices: dict[tuple[int, int], int] = {}
        for wave_id in table:
            self._indices.setdefault(_key_of(wave_id), len(self.table))
            self.table.append(wave_id)

    def add(self, wave_id: WaveId) -> int:
        key = _key_of(wave_id)
        index = self._indices.get(key)
        if index is None:
            index = self._indices[key] = len(self.table)
            self.table.append(wave_id)

        return index


def _key_of(wave_id: WaveId) -> tuple[int, int]:
    return wave_id.wave_archive_id, wave_id.wave_index


class NoteOption(enum.IntEnum):
    KEY = 0
    VOLUME = 1
    PAN = 2
    PITCH = 3


class NoteSettings(Protocol):
    original_key: int
    volume: int
    pan: int
    surround_pan: int
    pitch: float


def read_note_settings(item: NoteSettings, values: Mapping[int, int]) -> None:
    if NoteOption.KEY in values:
        item.original_key = unpack_bytes(values[NoteOption.KEY])[0]

    if NoteOption.VOLUME in values:
        item.volume = unpack_bytes(values[NoteOption.VOLUME])[0]

    if NoteOption.PAN in values:
        item.pan, item.surround_pan = pan_of(values[NoteOption.PAN])

    if NoteOption.PITCH in values:
        item.pitch = float_of(values[NoteOption.PITCH])


def note_setting_values(item: NoteSettings) -> dict[int, int]:
    return {
        NoteOption.KEY: packed_value(item.original_key),
        NoteOption.VOLUME: packed_value(item.volume),
        NoteOption.PAN: packed_value(item.pan, item.surround_pan),
        NoteOption.PITCH: raw_of(item.pitch),
    }


class NoteStart(Struct):
    wave_id_table_index: u32 = 0
    option_parameter: Options = field(default_factory=dict)


def read_note_start(reader: BinaryReader, offset: int, wave_ids: WaveIdTable) -> tuple[WaveId, dict[int, int]]:
    stored = NoteStart.read(reader, offset)
    wave_id = wave_ids.wave_id(stored.wave_id_table_index, offset)
    return wave_id, stored.option_parameter


def write_note_start(
    writer: BinaryWriter, wave_ids: WaveIdIndex, wave_id: WaveId, values: Mapping[B, int]
) -> dict[B, Slot]:
    writer.u32(wave_ids.add(wave_id))
    return write_bit_flags(writer, values)


class AdshrCurve(Struct, size=8):
    attack: u8 = 127
    decay: u8 = 127
    sustain: u8 = 127
    hold: u8 = 127
    release: u8 = 127
    padding = Padding(3)


def read_envelope(reader: BinaryReader, offset: int) -> AdshrCurve:
    return AdshrCurve.read(reader, envelope_curve(reader, offset))


def envelope_curve(reader: BinaryReader, offset: int) -> int:
    return Reference.read(reader, offset).target(offset)


def write_envelope(writer: BinaryWriter, curve: AdshrCurve) -> None:
    Reference(CURVE_REFERENCE_TYPE, size_of(Reference)).write(writer)
    curve.write(writer)
