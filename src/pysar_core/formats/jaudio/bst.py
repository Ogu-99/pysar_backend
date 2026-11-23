"""Read and write JAudio2 sound category tables.

read() preserves section and group structure together with typed sound records. write() rebuilds that structure.
The table links sequence and stream IDs to playback settings.
"""

import bisect
from collections import Counter
from dataclasses import dataclass, field
from typing import ClassVar

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, Slot
from pysar_core.binary.structs import Struct, layout_of, offset_of, u8, u16, u32
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats.jaudio.common import ALIGNMENT, OFFSET_SIZE
from pysar_core.platform import ByteOrder

MAGIC = b"BST "
VERSION = 1
HEADER_FORMAT = "4s4sB3sI16s"
HEADER_SIZE = 0x20

GROUP_FORMAT = "II"
TYPE_SHIFT = 24
OFFSET_MASK = (1 << TYPE_SHIFT) - 1
PATH_ENCODING = "ascii"

NO_CHORD = 0xFFFF

KIND_EFFECT = 1
KIND_MUSIC = 2
KIND_STREAM = 3
KIND_SHIFT = 4
KIND_MASK = 0b11
STANDARD_BIT = 0x40

ITEM_FORMAT = "BBHIBBH"
ITEM_FIELDS_SIZE = 0x0C
ITEM_ALIGNMENT = 4

ITEM_SIZES = {0x10: 0x14, 0x20: 0x0C, 0x30: 0x10}


class SeSound(Struct, size=0x06):
    TYPE: ClassVar[int] = 0x50

    priority: u8 = 0x80
    volume: u8 = 127
    audible_sw: u16 = 0
    sound_sw: u16 = 0


class BgmSound(Struct, size=0x08):
    TYPE: ClassVar[int] = 0x60

    priority: u8 = 0x70
    volume: u8 = 100
    resource_id: u16 = 0
    chord_res_id: u16 = NO_CHORD
    sound_sw: u16 = 0


class _StreamRecord(Struct, size=0x08):
    priority: u8 = 0x80
    volume: u8 = 0x50
    channel_ctrl: u16 = 0
    stream_file_name_offset: u32 = 0


@dataclass(slots=True)
class StreamSound:
    TYPE: ClassVar[int] = 0x70

    priority: int = 0x80
    volume: int = 0x50
    channel_ctrl: int = 0
    path: str = ""


@dataclass(slots=True)
class TableItem:
    type: int = 0x10
    priority: int = 0
    priority_2: int = 0
    resource_id: int = 0
    sw_bit: int = 0
    volume: int = 0
    p_track: int = 0
    seq_resource_id: int = 0
    rest: bytes = b""


Sound = SeSound | BgmSound | StreamSound | TableItem


@dataclass(slots=True)
class BstGroup:
    sounds: list[Sound] = field(default_factory=list)
    data: bytes | None = None


def type_of(sound: Sound) -> int:
    return sound.type if isinstance(sound, TableItem) else sound.TYPE


def kind_of(sound: Sound) -> int:
    return type_of(sound) >> KIND_SHIFT & KIND_MASK


@dataclass(slots=True)
class BstSection:
    groups: list[BstGroup] = field(default_factory=list)


@dataclass(slots=True)
class Bst:
    sections: list[BstSection] = field(default_factory=list)

    def sound(self, section: int, group: int, index: int) -> Sound:
        return self.sections[section].groups[group].sounds[index]


def is_bst(data: Buffer) -> bool:
    return bytes(data[: len(MAGIC)]) == MAGIC


def read(data: Buffer, *, check: bool = True) -> Bst:
    if not is_bst(data):
        raise FormatError("not a BST: it doesn't start with 'BST '", code="bad-magic", where="the file header")

    reader = BinaryReader(data, ByteOrder.BIG)
    header = reader.unpack_at(0, HEADER_FORMAT)
    _, reserved, version, reserved_2, root, reserved_3 = header
    if version != VERSION:
        raise UnsupportedError(f"bsts of version {version} aren't supported", code="unknown-version")

    if any(reserved + reserved_2 + reserved_3):
        raise UnsupportedError(
            "bsts with reserved bytes that aren't zero aren't supported", code="bad-value", where="the file header"
        )

    sections = [_read_offsets(reader, offset) for offset in _read_offsets(reader, root)]
    groups = [_read_group(reader, offset) for offsets in sections for offset in offsets]
    sizes = _Extents(reader, groups)
    bst = Bst()
    found = iter(groups)
    for offsets in sections:
        section = BstSection()
        for _ in offsets:
            word, items = next(found)
            section.groups.append(_group(reader, word, items, sizes))

        bst.sections.append(section)

    if check and write(bst) != bytes(data):
        raise UnsupportedError("bsts laid out otherwise aren't supported")

    return bst


def _read_group(reader: BinaryReader, offset: int) -> tuple[int, list[tuple[int, int]]]:
    count, word = reader.unpack_at(offset, GROUP_FORMAT)
    items = reader.unpack_records_at(offset + OFFSET_SIZE * 2, "I", count)
    return word, [(item >> TYPE_SHIFT, item & OFFSET_MASK) for (item,) in items]


class _Extents:
    def __init__(self, reader: BinaryReader, groups: list[tuple[int, list[tuple[int, int]]]]) -> None:
        starts = {offset for _, items in groups for _, offset in items}
        starts |= {word for word, _ in groups if word}
        for _, items in groups:
            for kind, offset in items:
                if kind == StreamSound.TYPE:
                    record = _StreamRecord.read(reader, offset)
                    starts.add(record.stream_file_name_offset)

        self.order = sorted(starts)
        self.size = reader.size
        self.common: dict[int, int] = {}
        counts: dict[int, Counter[int]] = {}
        for _, items in groups:
            for kind, offset in items:
                extent = self.extent(offset)
                if extent is not None:
                    counts.setdefault(kind, Counter())[extent] += 1

        for kind, found in counts.items():
            self.common[kind] = found.most_common(1)[0][0]

    def extent(self, offset: int) -> int | None:
        index = bisect.bisect_right(self.order, offset)
        if index >= len(self.order):
            return None

        return self.order[index] - offset

    def record_size(self, kind: int, offset: int) -> int:
        extent = self.extent(offset)
        if extent is not None:
            return extent

        common = self.common.get(kind, ITEM_SIZES.get(kind, ITEM_FIELDS_SIZE))
        return min(common, self.size - offset)


def _group(reader: BinaryReader, word: int, items: list[tuple[int, int]], sizes: _Extents) -> BstGroup:
    group = BstGroup()
    if word:
        extent = sizes.extent(word)
        if extent is None or not 0 < word < reader.size:
            raise UnsupportedError("bst groups whose word points at nothing aren't supported", code="bad-offset")

        group.data = reader.bytes_at(word, extent)

    for kind, offset in items:
        group.sounds.append(_read_sound(reader, kind, offset, sizes))

    return group


def _read_sound(reader: BinaryReader, kind: int, offset: int, sizes: _Extents) -> Sound:
    if kind == SeSound.TYPE:
        return SeSound.read(reader, offset)

    if kind == BgmSound.TYPE:
        return BgmSound.read(reader, offset)

    if kind == StreamSound.TYPE:
        stream = _StreamRecord.read(reader, offset)
        path = reader.cstring_at(stream.stream_file_name_offset, PATH_ENCODING)
        return StreamSound(stream.priority, stream.volume, stream.channel_ctrl, path)

    if kind & STANDARD_BIT:
        raise UnsupportedError(f"bst sounds of the type 0x{kind:02X} aren't supported")

    size = sizes.record_size(kind, offset)
    if size < ITEM_FIELDS_SIZE:
        raise UnsupportedError(
            f"bst sounds of the type 0x{kind:02X} shorter than 12 bytes aren't supported", offset=offset
        )

    fields = reader.unpack_at(offset, ITEM_FORMAT)
    priority, priority_2, resource_id, sw_bit, volume, p_track, seq_id = fields
    rest = reader.bytes_at(offset + ITEM_FIELDS_SIZE, size - ITEM_FIELDS_SIZE)
    return TableItem(kind, priority, priority_2, resource_id, sw_bit, volume, p_track, seq_id, rest)


def _read_offsets(reader: BinaryReader, position: int) -> list[int]:
    count = reader.u32_at(position)
    records = reader.unpack_records_at(position + OFFSET_SIZE, "I", count)
    return [offset for (offset,) in records]


def check_layout(data: Buffer) -> None:
    read(data)


def write(bst: Bst) -> bytes:
    writer = BinaryWriter(ByteOrder.BIG)
    header = (MAGIC, bytes(4), VERSION, bytes(3), HEADER_SIZE, bytes(16))
    writer.pack(HEADER_FORMAT, *header)

    writer.u32(len(bst.sections))
    section_slots = [writer.reserve("I") for _ in bst.sections]
    group_slots = []
    for section, slot in zip(bst.sections, section_slots, strict=True):
        writer.fill(slot, writer.pos)
        writer.u32(len(section.groups))
        group_slots += [(group, writer.reserve("I")) for group in section.groups]

    groups = []
    for group, slot in group_slots:
        writer.fill(slot, writer.pos)
        writer.u32(len(group.sounds))
        word = writer.reserve("I")
        writer.fill(word, 0)
        groups.append((group, word, [(sound, writer.reserve("I")) for sound in group.sounds]))

    path_slots = []
    for group, word, sound_slots in groups:
        if group.data is not None:
            writer.align(ITEM_ALIGNMENT)
            writer.fill(word, writer.pos)
            writer.write(group.data)

        for sound, slot in sound_slots:
            path_slots += _write_sound(writer, sound, slot)

    for path, slot in path_slots:
        writer.fill(slot, writer.pos)
        writer.cstring(path, PATH_ENCODING)

    writer.align(ALIGNMENT)
    return writer.getvalue()


def _write_sound(writer: BinaryWriter, sound: Sound, slot: Slot) -> list[tuple[str, Slot]]:
    if isinstance(sound, TableItem):
        writer.align(ITEM_ALIGNMENT)
    else:
        record = _StreamRecord if isinstance(sound, StreamSound) else type(sound)
        writer.align(layout_of(record).alignment)

    start = writer.pos
    if start > OFFSET_MASK:
        raise WriteError("bsts hold at most 16 MiB of sounds")

    writer.fill(slot, type_of(sound) << TYPE_SHIFT | start)
    if isinstance(sound, TableItem):
        _write_item(writer, sound)
        return []

    if not isinstance(sound, StreamSound):
        sound.write(writer)
        return []

    _StreamRecord(sound.priority, sound.volume, sound.channel_ctrl).write(writer)
    path_offset = start + offset_of(_StreamRecord, "stream_file_name_offset")
    return [(sound.path, Slot(path_offset, "I"))]


def _write_item(writer: BinaryWriter, item: TableItem) -> None:
    if not 0 <= item.type <= 0xFF or item.type & STANDARD_BIT:
        raise WriteError(f"bst sounds of the type 0x{item.type:X} have no TableItem")

    fields = (
        item.priority,
        item.priority_2,
        item.resource_id,
        item.sw_bit,
        item.volume,
        item.p_track,
        item.seq_resource_id,
    )
    writer.pack(ITEM_FORMAT, *fields)
    writer.write(item.rest)
