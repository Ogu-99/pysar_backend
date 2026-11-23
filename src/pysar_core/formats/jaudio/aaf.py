"""Read and write JAudio1 initialization archives.

read() retains AAF sections and their embedded resources. write() rebuilds the supported section layout.
wave_system_data() separates WSYS data from archive padding for the sound adapters.
"""

from collections.abc import Iterator
from dataclasses import dataclass, field

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, align_up
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats.jaudio import wsys
from pysar_core.formats.jaudio.common import ALIGNMENT, OFFSET_SIZE
from pysar_core.platform import ByteOrder

SOUND_TABLE = 1
BANKS = 2
WAVE_SYSTEMS = 3
SEQUENCE_ARCHIVE = 4
STREAM_LIST = 5
SOUND_SCENES = 6
FX_SCENES = 7

GAME_DATA = 8

LIST_SECTIONS = frozenset({BANKS, WAVE_SYSTEMS})
SINGLE_SECTIONS = frozenset({SOUND_TABLE, SEQUENCE_ARCHIVE, STREAM_LIST, SOUND_SCENES, FX_SCENES, GAME_DATA})

END = 0

ENTRY_FORMAT = "III"
ENTRY_SIZE = 3 * OFFSET_SIZE

WSYS_SIZE_OFFSET = 4

LOAD_AT_INIT = 0
LOAD_AFTER_SE = 1
LOAD_BY_SCENE = 2

DATA_ALIGNMENTS = (ALIGNMENT, 0x10)
MIN_ALIGNMENT = min(DATA_ALIGNMENTS)

PAIR_FORMAT = "II"
PAIR_SIZE = 2 * OFFSET_SIZE

SPLIT_TABLES = 3


@dataclass(slots=True)
class AafEntry:
    data: bytes | memoryview = b""
    flag: int = 0


@dataclass(slots=True)
class AafSection:
    section_id: int
    entries: list[AafEntry] = field(default_factory=list)
    split: bool = False


Place = tuple[int, int]


@dataclass(slots=True)
class Aaf:
    sections: list[AafSection] = field(default_factory=list)
    order: list[Place] | None = None
    alignment: int = ALIGNMENT

    def section(self, section_id: int) -> AafSection | None:
        return next((found for found in self.sections if found.section_id == section_id), None)

    def entries(self, section_id: int) -> list[AafEntry]:
        found = self.section(section_id)
        return [] if found is None else found.entries

    def data_of(self, section_id: int) -> bytes | memoryview | None:
        entries = self.entries(section_id)
        return entries[0].data if entries else None

    def places(self) -> Iterator[Place]:
        for section_index, section in enumerate(self.sections):
            for entry_index in range(len(section.entries)):
                yield section_index, entry_index


def is_aaf(data: Buffer) -> bool:
    reader = BinaryReader(data, ByteOrder.BIG)
    offsets: list[int] = []
    ids: set[int] = set()
    position = 0
    try:
        while (section_id := reader.u32_at(position)) != END:
            if section_id not in LIST_SECTIONS | SINGLE_SECTIONS:
                return False

            ids.add(section_id)
            found, position, _ = _read_entries(reader, position + OFFSET_SIZE, section_id)
            offsets += [offset for offset, _, _ in found]
    except FormatError:
        return False

    list_end = position + OFFSET_SIZE
    placed = all(offset >= list_end and not offset % MIN_ALIGNMENT for offset in offsets)

    return SOUND_TABLE in ids and placed


def padded(data: Buffer) -> bytes:
    return bytes(data).ljust(align_up(len(data), ALIGNMENT), b"\0")


def wave_system_data(entry: AafEntry) -> memoryview:
    data = memoryview(entry.data)
    if not wsys.is_wsys(data) or len(data) < WSYS_SIZE_OFFSET + OFFSET_SIZE:
        raise FormatError("the entry of a wave system doesn't hold a WSYS", code="bad-magic")

    size = int.from_bytes(data[WSYS_SIZE_OFFSET : WSYS_SIZE_OFFSET + 4], "big")
    if size > len(data):
        raise FormatError(f"the WSYS says it's {size} bytes, but its entry has {len(data)}", code="truncated")

    if any(data[size:]):
        raise UnsupportedError(
            "wave systems with data after their end aren't supported", offset=size, code="bad-layout"
        )

    return data[:size]


def read(data: Buffer) -> Aaf:
    reader = BinaryReader(data, ByteOrder.BIG)
    aaf = Aaf()

    stored: list[tuple[int, int, Place]] = []
    position = 0
    while (section_id := reader.u32_at(position)) != END:
        if section_id not in LIST_SECTIONS | SINGLE_SECTIONS:
            raise UnsupportedError(f"aaf sections of the id {section_id} aren't supported", offset=position)

        found, position, split = _read_entries(reader, position + OFFSET_SIZE, section_id)

        section = AafSection(section_id, split=split)
        for offset, size, flag in found:
            place = (len(aaf.sections), len(section.entries))
            stored.append((offset, size, place))
            section.entries.append(AafEntry(reader.view_at(offset, size), flag))

        aaf.sections.append(section)

    stored.sort()
    aaf.alignment = _alignment(reader, position + OFFSET_SIZE, stored)
    order = [place for _, _, place in stored]
    aaf.order = None if order == list(aaf.places()) else order
    return aaf


def _read_entries(reader: BinaryReader, position: int, section_id: int) -> tuple[list[tuple[int, int, int]], int, bool]:
    if section_id == SOUND_TABLE and reader.u32_at(position + PAIR_SIZE) != END:
        pairs = [reader.unpack_at(position + index * PAIR_SIZE, PAIR_FORMAT) for index in range(SPLIT_TABLES)]
        for offset, size in pairs:
            reader.check(offset, size)

        end = position + SPLIT_TABLES * PAIR_SIZE
        return [(offset, size, 0) for offset, size in pairs], end, True

    entries = []
    while section_id in SINGLE_SECTIONS or reader.u32_at(position) != END:
        offset, size, flag = reader.unpack_at(position, ENTRY_FORMAT)
        reader.check(offset, size)
        entries.append((offset, size, flag))
        position += ENTRY_SIZE
        if section_id in SINGLE_SECTIONS:
            return entries, position, False

    return entries, position + OFFSET_SIZE, False


def _alignment(reader: BinaryReader, list_end: int, stored: list[tuple[int, int, Place]]) -> int:
    first, *others = DATA_ALIGNMENTS
    try:
        _check_layout(reader, list_end, stored, first)
    except UnsupportedError as error:
        refused = error
    else:
        return first

    for alignment in others:
        try:
            _check_layout(reader, list_end, stored, alignment)
        except UnsupportedError:
            continue

        return alignment

    raise refused


def _check_layout(reader: BinaryReader, list_end: int, stored: list[tuple[int, int, Place]], alignment: int) -> None:
    end = list_end

    for offset, size, _ in stored:
        start = align_up(end, alignment)
        if offset < end:
            raise UnsupportedError("aafs whose entries overlap aren't supported", offset=offset, code="bad-layout")

        if offset != start or any(reader.view_at(end, start - end)):
            raise UnsupportedError(
                "aafs with data between their entries aren't supported", offset=end, code="bad-layout"
            )

        end = offset + size

    if reader.size != align_up(end, ALIGNMENT) or any(reader.view_at(end, reader.size - end)):
        raise UnsupportedError("aafs with data after their entries aren't supported", offset=end, code="bad-layout")


def write(aaf: Aaf) -> bytes:
    list_size = OFFSET_SIZE
    for section in aaf.sections:
        list_size += _check_section(section)

    offsets: dict[Place, int] = {}
    position = list_size
    for place in _order(aaf):
        section_index, entry_index = place
        entry = aaf.sections[section_index].entries[entry_index]
        offsets[place] = align_up(position, aaf.alignment)
        position = offsets[place] + len(entry.data)

    writer = BinaryWriter(ByteOrder.BIG)
    for section_index, section in enumerate(aaf.sections):
        writer.u32(section.section_id)
        for entry_index, entry in enumerate(section.entries):
            offset = offsets[section_index, entry_index]
            if section.split:
                writer.pack(PAIR_FORMAT, offset, len(entry.data))
            else:
                writer.pack(ENTRY_FORMAT, offset, len(entry.data), entry.flag)

        if section.section_id in LIST_SECTIONS:
            writer.u32(END)

    writer.u32(END)
    for place in _order(aaf):
        section_index, entry_index = place
        writer.zeros(offsets[place] - writer.pos)
        writer.write(aaf.sections[section_index].entries[entry_index].data)

    writer.align(ALIGNMENT)
    return writer.getvalue()


def _check_section(section: AafSection) -> int:
    section_id = section.section_id
    if section_id == END or section_id not in LIST_SECTIONS | SINGLE_SECTIONS:
        raise WriteError(f"aafs have no sections of the id {section_id}")

    count = len(section.entries)
    if section.split:
        if section_id != SOUND_TABLE or count != SPLIT_TABLES:
            raise WriteError(f"only a sound table splits, in {SPLIT_TABLES} entries")

        if any(entry.flag for entry in section.entries):
            raise WriteError("the parts of a split sound table have no flags")

        return OFFSET_SIZE + count * PAIR_SIZE

    if section_id in SINGLE_SECTIONS and count != 1:
        raise WriteError(f"an AAF section of the id {section_id} has one entry")

    if section_id == SOUND_TABLE and section.entries[0].flag != END:
        raise WriteError("the flag of a sound table that isn't split is 0")

    size = OFFSET_SIZE + count * ENTRY_SIZE
    return size + OFFSET_SIZE if section_id in LIST_SECTIONS else size


def _order(aaf: Aaf) -> list[Place]:
    places = list(aaf.places())
    if aaf.order is None:
        return places

    if sorted(aaf.order) != places:
        raise WriteError("the order of an AAF's data needs every entry once")

    return aaf.order
