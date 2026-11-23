"""Read and write NintendoWare instrument banks for newer consoles.

read() loads programs with their key and velocity regions. write() emits the target bank version.
Wave IDs refer to companion wave archives instead of embedded sample data.
"""

import enum
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import ClassVar, Generic, TypeVar

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer
from pysar_core.binary.structs import Count, RangeEnd, Reserved, Struct, offset_of, size_of, u8, u32
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats.nw.common import (
    NULL_OFFSET,
    OPTION_SIZE,
    ElementType,
    FileHeader,
    Reference,
    block_body,
    check_block_types,
    check_unstored,
    options_of,
    packed_value,
    point_reference,
    read_reference_table,
    reserve_reference,
    unpack_bytes,
    write_block,
    write_file_header,
)
from pysar_core.formats.nw.notes import (
    AdshrCurve,
    NoteOption,
    NoteStart,
    WaveId,
    WaveIdIndex,
    WaveIdTable,
    envelope_curve,
    note_setting_values,
    read_note_settings,
    read_note_start,
    write_envelope,
    write_note_start,
)
from pysar_core.platform import Family, Platform
from pysar_core.versions import Version, VersionRange, by_platform, family_versions

KIND = "BNK"
PLATFORM_VERSIONS = by_platform(
    {Family.CTR: VersionRange(Version(1, 0), Version(1, 0, 1)), Family.CAFE: VersionRange(Version(0, 1), Version(0, 1))}
)
VERSIONS = family_versions(PLATFORM_VERSIONS)

BLOCK_TYPES = (ElementType.BNK_INFO_BLOCK,)

# Key and velocity ranges use inclusive MIDI bounds from 0 through 127.
ALL_VALUES = range(128)
RANGE_TABLE_RUNS = 11

INTERPOLATION_POLYPHASE = 0
INTERPOLATION_LINEAR = 1
INTERPOLATION_NONE = 2


class VelocityRegionOption(enum.IntEnum):
    KEY = NoteOption.KEY.value
    VOLUME = NoteOption.VOLUME.value
    PAN = NoteOption.PAN.value
    PITCH = NoteOption.PITCH.value
    INSTRUMENT_NOTE_PARAM = 4
    ENVELOPE = 9


BASIC_PARAMS = frozenset(VelocityRegionOption)

VELOCITY_REGION_FIELDS = {
    VelocityRegionOption.KEY: ("original_key",),
    VelocityRegionOption.VOLUME: ("volume",),
    VelocityRegionOption.PAN: ("pan", "surround_pan"),
    VelocityRegionOption.PITCH: ("pitch",),
    VelocityRegionOption.INSTRUMENT_NOTE_PARAM: ("ignore_note_off", "key_group", "interpolation_type"),
    VelocityRegionOption.ENVELOPE: ("adshr_curve",),
}


class _InfoBlockBody(Struct, size=0x10):
    wave_id_table: Reference = field(default_factory=Reference)
    instrument_reference_table: Reference = field(default_factory=Reference)


class _DirectTable(Struct, size=8):
    region: Reference = field(default_factory=Reference)


class _RangeTable(Struct):
    count = Count(u32, "border_table", "region_table")
    border_table: list[u8] = field(default_factory=list)
    region_table: list[Reference] = field(default_factory=list)


class _IndexTable(Struct):
    min: u8 = 0
    max = RangeEnd(u8, "min", "region_table")
    padding = Reserved(2)
    region_table: list[Reference] = field(default_factory=list)


@dataclass(slots=True)
class VelocityRegion:
    TYPE: ClassVar[int] = ElementType.BNK_VELOCITY_REGION

    wave_id: WaveId = field(default_factory=WaveId)
    original_key: int = 60
    volume: int = 127
    pan: int = 64
    surround_pan: int = 0
    pitch: float = 1.0
    ignore_note_off: bool = False
    key_group: int = 0
    interpolation_type: int = INTERPOLATION_POLYPHASE
    adshr_curve: AdshrCurve = field(default_factory=AdshrCurve)
    options: frozenset[VelocityRegionOption] = BASIC_PARAMS


R = TypeVar("R", bound="KeyRegion | VelocityRegion")


@dataclass(slots=True)
class DirectTable(Generic[R]):
    TYPE: ClassVar[int] = ElementType.BNK_DIRECT_TABLE

    region: R

    def entries(self) -> list[R | None]:
        return [self.region]

    def covered(self) -> list[range]:
        return [ALL_VALUES]

    def stored(self, references: list[Reference]) -> _DirectTable:
        (reference,) = references
        return _DirectTable(reference)


@dataclass(slots=True)
class RangeTable(Generic[R]):
    TYPE: ClassVar[int] = ElementType.BNK_RANGE_TABLE

    borders: list[int] = field(default_factory=list)
    regions: list[R | None] = field(default_factory=list)

    def entries(self) -> list[R | None]:
        return list(self.regions)

    def covered(self) -> list[range]:
        covered = []
        first = ALL_VALUES.start
        for border in self.borders:
            covered.append(range(first, border + 1))
            first = max(first, border + 1)

        return covered

    def stored(self, references: list[Reference]) -> _RangeTable:
        return _RangeTable(self.borders, references)


@dataclass(slots=True)
class IndexTable(Generic[R]):
    TYPE: ClassVar[int] = ElementType.BNK_INDEX_TABLE

    min: int = 0
    regions: list[R | None] = field(default_factory=list)

    @property
    def max(self) -> int:
        return self.min + len(self.regions) - 1

    def entries(self) -> list[R | None]:
        return list(self.regions)

    def covered(self) -> list[range]:
        return [range(value, value + 1) for value in range(self.min, self.max + 1)]

    def stored(self, references: list[Reference]) -> _IndexTable:
        return _IndexTable(self.min, references)


RegionTable = DirectTable[R] | RangeTable[R] | IndexTable[R]


@dataclass(slots=True)
class KeyRegion:
    TYPE: ClassVar[int] = ElementType.BNK_KEY_REGION

    velocity_regions: RegionTable[VelocityRegion]


@dataclass(slots=True)
class Instrument:
    TYPE: ClassVar[int] = ElementType.BNK_INSTRUMENT

    key_regions: RegionTable[KeyRegion]


@dataclass(slots=True)
class Layout:
    instrument_order: list[int] = field(default_factory=list)
    wave_ids: list[WaveId] = field(default_factory=list)
    # Empty slots stored as a null offset with a type other than the null type. Writing uses the null type.
    untyped_nulls: int = 0


@dataclass(slots=True)
class Bank:
    instruments: list[Instrument | None] = field(default_factory=list)
    platform: Platform = Platform.THREE_DS
    version: Version = VERSIONS[Family.CTR].newest
    layout: Layout = field(default_factory=Layout)


Part = tuple[range, R]


def region_table(parts: list[Part[R]]) -> RegionTable[R] | None:
    runs: list[tuple[range, R | None]] = []
    end = ALL_VALUES.start
    for values, region in parts:
        in_order = end <= values.start < values.stop <= ALL_VALUES.stop
        if values.step != 1 or not in_order:
            raise ValueError(f"the parts of a table can't cover {values}")

        if values.start > end:
            runs.append((range(end, values.start), None))

        runs.append((values, region))
        end = values.stop

    if not parts:
        return None

    values, region = parts[0]
    if values == ALL_VALUES:
        return DirectTable(region)

    if len(runs) <= RANGE_TABLE_RUNS:
        borders = [run[-1] for run, _ in runs]
        regions = [region for _, region in runs]
        if borders[-1] != ALL_VALUES[-1]:
            borders.append(ALL_VALUES[-1])
            regions.append(None)

        return RangeTable(borders, regions)

    by_value: list[R | None] = [None] * end
    for run, found in runs:
        for value in run:
            by_value[value] = found

    return IndexTable(ALL_VALUES.start, by_value)


def table_parts(table: RegionTable[R]) -> list[Part[R]]:
    parts: list[Part[R]] = []
    for values, region in zip(table.covered(), table.entries(), strict=True):
        reachable = range(values.start, min(values.stop, ALL_VALUES.stop))
        if region is None or not reachable:
            continue

        if parts:
            last_values, last_region = parts[-1]
            if last_region is region and last_values.stop == reachable.start:
                parts[-1] = (range(last_values.start, reachable.stop), region)
                continue

        parts.append((reachable, region))

    return parts


def read(data: Buffer) -> Bank:
    reader = BinaryReader(data)
    header = FileHeader.read(reader, KIND)
    header.require_version(PLATFORM_VERSIONS)
    check_block_types(header, BLOCK_TYPES)
    block = header.require_block(ElementType.BNK_INFO_BLOCK)

    reader = block_body(reader, block, "INFO")
    body = 0
    info = _InfoBlockBody.read(reader, body)
    wave_ids = WaveIdTable.read(reader, info.wave_id_table.target(body))
    table = info.instrument_reference_table.target(body)
    bank_reader = _Reader(reader, wave_ids)
    instruments, starts = bank_reader.instruments(table)
    bank = Bank(instruments, header.platform, header.version)
    bank.layout.untyped_nulls = bank_reader.untyped_nulls

    stored_order = sorted(starts, key=starts.__getitem__)
    if stored_order != list(starts):
        bank.layout.instrument_order = stored_order

    if wave_ids_of(bank).table != wave_ids.wave_ids:
        bank.layout.wave_ids = wave_ids.wave_ids

    return bank


class _Reader:
    def __init__(self, reader: BinaryReader, wave_ids: WaveIdTable) -> None:
        self.reader = reader
        self.wave_ids = wave_ids
        self.untyped_nulls = 0

    def is_empty(self, reference: Reference) -> bool:
        # The game can't follow a null offset whatever its type, so such a slot is empty.
        if reference.type_id == ElementType.BNK_NULL:
            return True

        if reference.is_null:
            self.untyped_nulls += 1
            return True

        return False

    def instruments(self, table: int) -> tuple[list[Instrument | None], dict[int, int]]:
        instruments: list[Instrument | None] = []
        starts: dict[int, int] = {}
        for program, reference in enumerate(read_reference_table(self.reader, table)):
            if self.is_empty(reference):
                instruments.append(None)
                continue

            start = reference.target(table, ElementType.BNK_INSTRUMENT)
            instruments.append(Instrument(self._table(start, self._key_region)))
            starts[program] = start

        return instruments, starts

    def _key_region(self, offset: int) -> KeyRegion:
        return KeyRegion(self._table(offset, self._velocity_region))

    def _table(self, owner: int, read_region: Callable[[int], R]) -> RegionTable[R]:
        reference = Reference.read(self.reader, owner)
        start = reference.target(owner)
        if reference.type_id == ElementType.BNK_DIRECT_TABLE:
            direct = _DirectTable.read(self.reader, start)
            (region,) = self._regions([direct.region], start, read_region)
            if region is None:
                raise FormatError("a direct table has no region", offset=start, code="bad-offset")

            return DirectTable(region)

        if reference.type_id == ElementType.BNK_RANGE_TABLE:
            ranges = _RangeTable.read(self.reader, start)
            regions = self._regions(ranges.region_table, start, read_region)
            return RangeTable(ranges.border_table, regions)

        if reference.type_id == ElementType.BNK_INDEX_TABLE:
            index = _IndexTable.read(self.reader, start)
            regions = self._regions(index.region_table, start, read_region)
            return IndexTable(index.min, regions)

        raise FormatError(f"unknown type of region table 0x{reference.type_id:04X}", offset=owner, code="bad-value")

    def _regions(self, references: list[Reference], table: int, read_region: Callable[[int], R]) -> list[R | None]:
        regions: list[R | None] = []
        found: dict[int, R] = {}
        for reference in references:
            if self.is_empty(reference):
                regions.append(None)
                continue

            start = reference.target(table)
            if start not in found:
                found[start] = read_region(start)

            regions.append(found[start])

        return regions

    def _velocity_region(self, offset: int) -> VelocityRegion:
        wave_id, values = read_note_start(self.reader, offset, self.wave_ids)
        options = options_of(VelocityRegionOption, values, offset)
        region = VelocityRegion(wave_id, options=options)

        read_note_settings(region, values)
        if VelocityRegionOption.INSTRUMENT_NOTE_PARAM in values:
            note_param = values[VelocityRegionOption.INSTRUMENT_NOTE_PARAM]
            ignore_note_off, key_group, interpolation_type, _ = unpack_bytes(note_param)
            region.ignore_note_off = bool(ignore_note_off)
            region.key_group = key_group
            region.interpolation_type = interpolation_type

        if VelocityRegionOption.ENVELOPE in values:
            reference = offset + values[VelocityRegionOption.ENVELOPE]
            curve = envelope_curve(self.reader, reference)
            if region.options == BASIC_PARAMS:
                self._check_basic_curve(offset, curve)

            region.adshr_curve = AdshrCurve.read(self.reader, curve)

        return region

    def _check_basic_curve(self, offset: int, curve: int) -> None:
        mask = offset + offset_of(NoteStart, "option_parameter")
        values_size = OPTION_SIZE * len(BASIC_PARAMS)
        expected = mask + OPTION_SIZE + values_size + size_of(Reference)
        if curve != expected:
            raise UnsupportedError("a velocity region's envelope isn't where the game reads it", offset=offset)


def write(bank: Bank) -> bytes:
    writer = BinaryWriter(bank.platform.byte_order)
    block_count = len(BLOCK_TYPES)
    header = write_file_header(writer, bank.platform, KIND, bank.version, block_count)
    slots = dict(zip(BLOCK_TYPES, header.blocks, strict=True))

    with write_block(writer, slots, ElementType.BNK_INFO_BLOCK, "INFO", padded=False):
        body = writer.pos
        wave_id_slot = reserve_reference(writer)
        instrument_slot = reserve_reference(writer)

        point_reference(writer, instrument_slot, ElementType.TABLE_REFERENCE, body)
        wave_ids = WaveIdIndex(bank.layout.wave_ids)
        _Writer(writer, wave_ids).instruments(bank)

        point_reference(writer, wave_id_slot, ElementType.TABLE_EMBEDDING, body)
        WaveIdTable(wave_ids.table).write(writer)

    writer.fill(header.file_size, writer.pos)
    return writer.getvalue()


class _Writer:
    def __init__(self, writer: BinaryWriter, wave_ids: WaveIdIndex) -> None:
        self.writer = writer
        self.wave_ids = wave_ids

    def instruments(self, bank: Bank) -> None:
        writer = self.writer
        table = writer.pos
        writer.u32(len(bank.instruments))
        slots = [reserve_reference(writer) for _ in bank.instruments]
        for slot, instrument in zip(slots, bank.instruments, strict=True):
            if instrument is None:
                writer.fill(slot, ElementType.BNK_NULL, NULL_OFFSET)
            elif not isinstance(instrument, Instrument):
                raise WriteError(f"not an instrument: {instrument!r}")

        for program, instrument in _stored_order(bank):
            point_reference(writer, slots[program], Instrument.TYPE, table)
            self._table(instrument.key_regions, KeyRegion, self._key_region)

    def _key_region(self, region: KeyRegion) -> None:
        self._table(region.velocity_regions, VelocityRegion, self._velocity_region)

    def _table(self, table: RegionTable[R], region_type: type[R], write_region: Callable[[R], None]) -> None:
        if not isinstance(table, DirectTable | RangeTable | IndexTable):
            raise WriteError(f"not a table of regions: {table!r}")

        writer = self.writer
        owner = writer.pos
        slot = reserve_reference(writer)
        entries = table.entries()
        point_reference(writer, slot, table.TYPE, owner)

        start = writer.pos
        placeholders = [Reference()] * len(entries)
        table.stored(placeholders).write(writer)

        offsets: dict[int, int] = {}
        for region in _distinct_regions(table):
            if not isinstance(region, region_type):
                raise WriteError(f"expected a {region_type.__name__} in a table, got {region!r}")

            offsets[id(region)] = writer.pos - start
            write_region(region)

        references = [
            Reference(ElementType.BNK_NULL) if region is None else Reference(region.TYPE, offsets[id(region)])
            for region in entries
        ]
        stored = table.stored(references)
        writer.write_at(start, stored.to_bytes(byte_order=writer.byte_order))

    def _velocity_region(self, region: VelocityRegion) -> None:
        check_unstored(region, VELOCITY_REGION_FIELDS)
        note_param = region.ignore_note_off, region.key_group, region.interpolation_type
        values = {
            **note_setting_values(region),
            VelocityRegionOption.INSTRUMENT_NOTE_PARAM: packed_value(*note_param),
            VelocityRegionOption.ENVELOPE: 0,
        }
        stored = {bit: value for bit, value in values.items() if bit in region.options}

        writer = self.writer
        start = writer.pos
        slots = write_note_start(writer, self.wave_ids, region.wave_id, stored)
        if VelocityRegionOption.ENVELOPE in slots:
            writer.fill(slots[VelocityRegionOption.ENVELOPE], writer.pos - start)
            write_envelope(writer, region.adshr_curve)


def _stored_order(bank: Bank) -> list[tuple[int, Instrument]]:
    ranks = {program: rank for rank, program in enumerate(bank.layout.instrument_order)}
    instruments = [
        (program, instrument) for program, instrument in enumerate(bank.instruments) if instrument is not None
    ]
    instruments.sort(key=lambda item: ranks.get(item[0], len(ranks)))
    return instruments


def _distinct_regions(table: RegionTable[R]) -> list[R]:
    distinct: dict[int, R] = {}
    for region in table.entries():
        if region is not None:
            distinct.setdefault(id(region), region)

    return list(distinct.values())


def velocity_regions(bank: Bank) -> list[VelocityRegion]:
    return [
        region
        for _, instrument in _stored_order(bank)
        for key_region in _distinct_regions(instrument.key_regions)
        for region in _distinct_regions(key_region.velocity_regions)
    ]


def wave_ids_of(bank: Bank) -> WaveIdIndex:
    wave_ids = WaveIdIndex(bank.layout.wave_ids)
    for region in velocity_regions(bank):
        wave_ids.add(region.wave_id)

    return wave_ids
