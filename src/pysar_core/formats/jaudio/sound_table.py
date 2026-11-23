"""Read and write JAudio1 sound-control tables.

read() loads category settings and sound entries. write() stores the supported table layout.
The JAudio1 archive adapter associates these records with sequence and stream resources.
"""

from dataclasses import dataclass, field, replace
from typing import Annotated

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, align_up
from pysar_core.binary.structs import Reserved, Struct, f32, size_of, u8, u16, u32
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats.jaudio.common import ALIGNMENT
from pysar_core.platform import ByteOrder

SE_CATEGORY_COUNT = 16
SEQUENCE_CATEGORY = 16
STREAM_CATEGORY = 17
CATEGORY_COUNT = 18

TYPE_SHIFT = 30
TYPE_SE = 0b00
TYPE_SEQUENCE = 0b10
TYPE_STREAM = 0b11
CATEGORY_SHIFT = 12
CATEGORY_MASK = 0xFF
INDEX_MASK = 0x3FF

TYPE_CATEGORIES = {TYPE_SEQUENCE: SEQUENCE_CATEGORY, TYPE_STREAM: STREAM_CATEGORY}


NO_TRACK = 0xFF
NO_OFFSET_NUMBER = 0xFFFF


class Category(Struct, size=0x04):
    count: u16 = 0
    first: u16 = 0


class TableHeader(Struct, size=0x50):
    se_info_format: u8 = 6
    sequence_info_format: u8 = 0
    stream_info_format: u8 = 6
    version: u8 = 0x0A
    record_count: u16 = 0
    categories: Annotated[tuple[Category, ...], CATEGORY_COUNT] = tuple(Category() for _ in range(CATEGORY_COUNT))
    padding = Reserved(2)


class SoundInfo(Struct, size=0x10):
    flag: u32 = 0
    priority: u8 = 0x80
    track_number: u8 = NO_TRACK
    offset_no: u16 = NO_OFFSET_NUMBER
    pitch: f32 = 1.0
    volume: Annotated[tuple[u8, ...], 4] = (0x7F, 0xFF, 0, 0)


HEADER_SIZE = size_of(TableHeader)
RECORD_SIZE = size_of(SoundInfo)


@dataclass(slots=True)
class SoundTable:
    header: TableHeader = field(default_factory=TableHeader)
    records: list[SoundInfo] = field(default_factory=list)

    def category(self, index: int) -> list[SoundInfo]:
        found = self.header.categories[index]
        return self.records[found.first : found.first + found.count]

    @property
    def se_category_max(self) -> int:
        used = [index for index, found in enumerate(self.header.categories[:SE_CATEGORY_COUNT]) if found.count]
        return max(used, default=-1) + 1

    def info(self, sound_id: int) -> SoundInfo | None:
        _, category, index = split_sound_id(sound_id)
        found = self.header.categories[category]
        if index >= found.count:
            return None

        return self.records[found.first + index]


def sound_id(sound_type: int, index: int, category: int = 0) -> int:
    if sound_type not in (TYPE_SE, TYPE_SEQUENCE, TYPE_STREAM):
        raise ValueError(f"sounds have no type {sound_type}")

    if not 0 <= index <= INDEX_MASK:
        raise ValueError(f"sounds have indices up to {INDEX_MASK}, not {index}")

    if sound_type != TYPE_SE and category:
        raise ValueError("only sound effects have categories of their own")

    if not 0 <= category < SE_CATEGORY_COUNT:
        raise ValueError(f"sound effects have no category {category}")

    return sound_type << TYPE_SHIFT | category << CATEGORY_SHIFT | index


def split_sound_id(sound_id: int) -> tuple[int, int, int]:
    sound_type = sound_id >> TYPE_SHIFT & 0b11
    index = sound_id & INDEX_MASK
    if sound_type == TYPE_SE:
        category = sound_id >> CATEGORY_SHIFT & CATEGORY_MASK
        if category >= SE_CATEGORY_COUNT:
            raise ValueError(f"sound effects have no category {category}")

        return sound_type, category, index

    category_of_type = TYPE_CATEGORIES.get(sound_type)
    if category_of_type is None:
        raise ValueError(f"the sound id 0x{sound_id:08X} is of no type")

    return sound_type, category_of_type, index


def read(data: Buffer) -> SoundTable:
    reader = BinaryReader(data, ByteOrder.BIG)
    header = TableHeader.read(reader, 0)
    count = header.record_count
    end = HEADER_SIZE + count * RECORD_SIZE
    if end > reader.size:
        raise FormatError(f"the sound table has {count} records, but room for fewer", code="truncated")

    records = [SoundInfo.read(reader, HEADER_SIZE + index * RECORD_SIZE) for index in range(count)]
    for index, found in enumerate(header.categories):
        if found.first + found.count > count:
            raise FormatError(
                f"category {index} of the sound table ends after its records", offset=HEADER_SIZE, code="bad-count"
            )

    padding = reader.view_at(end, reader.size - end)
    if reader.size != align_up(end, ALIGNMENT) or any(padding):
        raise UnsupportedError(
            "sound tables with data after their records aren't supported", offset=end, code="bad-layout"
        )

    return SoundTable(header, records)


def write(table: SoundTable) -> bytes:
    count = len(table.records)
    for index, found in enumerate(table.header.categories):
        if found.first + found.count > count:
            raise WriteError(f"category {index} of the sound table ends after its records")

    writer = BinaryWriter(ByteOrder.BIG)
    replace(table.header, record_count=count).write(writer)
    for record in table.records:
        record.write(writer)

    writer.align(ALIGNMENT)
    return writer.getvalue()
