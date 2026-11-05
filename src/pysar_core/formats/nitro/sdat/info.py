"""Define Nintendo DS archive playback records.

INFO records connect sounds to banks and players. Group records identify resources loaded together.
The SDAT archive reader and writer use these layouts for the stored INFO block.
"""

from dataclasses import field
from typing import Annotated, Any

from pysar_core.binary.structs import Count, Kind, Padding, ReadContext, Reserved, Struct, WriteContext, u8, u16, u32
from pysar_core.errors import WriteError
from pysar_core.formats.nw4r.fields import Offset, OptionalOffset, Table

NO_WAVE_ARC = 0xFFFF
NO_CHANNEL = 0xFF

GROUP_ITEM_SEQ = 0
GROUP_ITEM_BANK = 1
GROUP_ITEM_WAVE_ARC = 2
GROUP_ITEM_SEQ_ARC = 3

LOAD_SEQ = 0x01
LOAD_BANK = 0x02
LOAD_WAVE = 0x04
LOAD_SEQ_ARC = 0x08

WAVE_ARC_SINGLE_LOAD = 0x01

STRM_FORCE_STEREO = 0x01

U24_SIZE = 3


class _U24(Kind):
    @property
    def format(self) -> str:
        return f"{U24_SIZE}s"

    def decode(self, context: ReadContext, values: tuple[Any, ...], offset: int) -> Any:
        (raw,) = values
        return int.from_bytes(raw, context.reader.byte_order.int_order)

    def encode(self, context: WriteContext, value: Any, offset: int) -> tuple[Any, ...]:
        try:
            return (value.to_bytes(U24_SIZE, context.writer.byte_order.int_order),)
        except OverflowError as error:
            raise WriteError(f"value {value!r} is outside the unsigned 24-bit range") from error


u24 = Annotated[int, _U24()]


class SeqParam(Struct, size=0x08):
    bank_no: u16 = 0
    volume: u8 = 127
    channel_prio: u8 = 64
    player_prio: u8 = 64
    player_no: u8 = 0
    padding = Reserved(2)


class SeqInfo(Struct, size=0x0C):
    file_id: u32 = 0
    param: SeqParam = field(default_factory=SeqParam)


class SeqArcInfo(Struct, size=0x04):
    file_id: u32 = 0


class BankInfo(Struct, size=0x0C):
    file_id: u32 = 0
    wave_arc_no: Annotated[tuple[u16, ...], 4] = (NO_WAVE_ARC,) * 4


class WaveArcInfo(Struct, size=0x04):
    file_id: u24 = 0
    flags: u8 = 0


class PlayerInfo(Struct, size=0x08):
    seq_max: u8 = 1
    padding = Padding(1)
    alloc_ch_bit_flag: u16 = 0xFFFF
    heap_size: u32 = 0


class GroupItem(Struct, size=0x08):
    type: u8 = GROUP_ITEM_SEQ
    load_flag: u8 = LOAD_SEQ | LOAD_BANK | LOAD_WAVE
    padding = Padding(2)
    index: u32 = 0


class GroupInfo(Struct):
    count = Count(u32, "item")
    item: list[GroupItem] = field(default_factory=list)


class StrmPlayerInfo(Struct, size=0x18):
    num_channels: u8 = 0
    ch_no_list: Annotated[tuple[u8, ...], 16] = (NO_CHANNEL,) * 16
    padding = Reserved(7)


class StrmInfo(Struct, size=0x0C):
    file_id: u32 = 0
    volume: u8 = 127
    player_prio: u8 = 64
    player_no: u8 = 0
    flags: u8 = 0
    padding = Reserved(4)


class Info(Struct, size=0x38):
    seq_offset: Offset[Table[OptionalOffset[SeqInfo]]] = field(default_factory=list)
    seq_arc_offset: Offset[Table[OptionalOffset[SeqArcInfo]]] = field(default_factory=list)
    bank_offset: Offset[Table[OptionalOffset[BankInfo]]] = field(default_factory=list)
    wave_arc_offset: Offset[Table[OptionalOffset[WaveArcInfo]]] = field(default_factory=list)
    player_info_offset: Offset[Table[OptionalOffset[PlayerInfo]]] = field(default_factory=list)
    group_info_offset: Offset[Table[OptionalOffset[GroupInfo]]] = field(default_factory=list)
    strm_player_info_offset: Offset[Table[OptionalOffset[StrmPlayerInfo]]] = field(default_factory=list)
    strm_offset: Offset[Table[OptionalOffset[StrmInfo]]] = field(default_factory=list)
    padding = Reserved(24)
