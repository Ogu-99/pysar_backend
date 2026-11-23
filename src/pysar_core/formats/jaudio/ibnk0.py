"""Read and write pointer-based JAudio instrument banks.

read() handles version 0 IBNK records and their shared effects. write() lays out the bank with its program table.
The ibnks module selects this layout or the chunk-based version 1 layout.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Annotated, TypeVar

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, align_up
from pysar_core.binary.structs import Reserved, Struct, f32, s8, size_of, u8, u16, u32
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats.jaudio.common import ALIGNMENT, OFFSET_SIZE, Tag
from pysar_core.formats.jaudio.ibnk import (
    FIRST_END_MODE,
    HEADER_FORMAT,
    HEADER_SIZE,
    MAGIC,
    RESERVED_SIZE,
    SENSE_VELOCITY,
    TARGET_VOLUME,
    EnvelopePoint,
    VelocityRegion,
    is_ibnk,
)
from pysar_core.platform import ByteOrder

VERSION = 0
BANK_TAG = b"BANK"
INST_TAG = b"INST"
PER2_TAG = b"PER2"
PERC_TAG = b"PERC"
PROGRAM_COUNT = 0xF0

INSTRUMENT_PROGRAMS = range(0x00, 0x80)
VOICE_PROGRAMS = range(0x80, 0xE4)
DRUM_SET_PROGRAMS = range(0xE4, PROGRAM_COUNT)
TABLE_END = HEADER_SIZE + len(BANK_TAG) + PROGRAM_COUNT * OFFSET_SIZE
NO_OFFSET = 0

SLOTS = 2
DRUM_KEYS = 128
POINT_SIZE = size_of(EnvelopePoint)

ENVELOPES = "envelopes"
OSCILLATORS = "oscillators"
RANDS = "rands"
SENSES = "senses"
VELOCITY_REGIONS = "velocity regions"
KEY_REGIONS = "key regions"
INSTRUMENTS = "instruments"
PERCUSSION_KEYS = "percussion keys"
DRUM_SETS = "drum sets"
GROUP_ALIGNMENTS = {
    ENVELOPES: 0x20,
    OSCILLATORS: 0x10,
    RANDS: 0x10,
    SENSES: 0x10,
    VELOCITY_REGIONS: 0x10,
    KEY_REGIONS: 0x10,
    INSTRUMENTS: 0x20,
    PERCUSSION_KEYS: 0x20,
    DRUM_SETS: 0x20,
}
RECORD_STRIDES = {
    ENVELOPES: 0x20,
    OSCILLATORS: 0x20,
    RANDS: 0x10,
    SENSES: 0x10,
    VELOCITY_REGIONS: 0x10,
    KEY_REGIONS: 0x10,
    INSTRUMENTS: 0x20,
    PERCUSSION_KEYS: 0x20,
    DRUM_SETS: 0x20,
}


class Rand(Struct, size=0x10):
    target: u8 = TARGET_VOLUME
    padding = Reserved(3)
    base: f32 = 1.0
    range: f32 = 0.0
    padding = Reserved(4)


class Sense(Struct, size=0x0C):
    target: u8 = TARGET_VOLUME
    sense_type: u8 = SENSE_VELOCITY
    max_point: u8 = 0
    padding = Reserved(1)
    start_level: f32 = 1.0
    end_level: f32 = 1.0


class _OscillatorRecord(Struct, size=0x18):
    target: u8 = TARGET_VOLUME
    padding = Reserved(3)
    rate: f32 = 1.0
    attack_envelope: u32 = NO_OFFSET
    release_envelope: u32 = NO_OFFSET
    width: f32 = 1.0
    vertex: f32 = 0.0


class _InstRecord(Struct, size=0x2C):
    tag = Tag(INST_TAG)
    flag: u32 = 0
    volume: f32 = 1.0
    pitch: f32 = 1.0
    oscillators: Annotated[tuple[u32, ...], SLOTS] = (NO_OFFSET,) * SLOTS
    rands: Annotated[tuple[u32, ...], SLOTS] = (NO_OFFSET,) * SLOTS
    senses: Annotated[tuple[u32, ...], SLOTS] = (NO_OFFSET,) * SLOTS
    key_region_count: u32 = 0


class _KeyRegionRecord(Struct, size=0x08):
    key: u8 = 127
    padding = Reserved(3)
    velocity_count: u32 = 0


class _PercussionKeyRecord(Struct, size=0x14):
    volume: f32 = 1.0
    pitch: f32 = 1.0
    rands: Annotated[tuple[u32, ...], SLOTS] = (NO_OFFSET,) * SLOTS
    velocity_count: u32 = 0


class _PercRecord(Struct, size=0x288):
    tag = Tag(PERC_TAG)
    padding = Reserved(0x84)
    keys: Annotated[tuple[u32, ...], DRUM_KEYS] = (NO_OFFSET,) * DRUM_KEYS


class _Per2Record(Struct, size=0x408):
    tag = Tag(PER2_TAG)
    padding = Reserved(0x84)
    keys: Annotated[tuple[u32, ...], DRUM_KEYS] = (NO_OFFSET,) * DRUM_KEYS
    pans: Annotated[tuple[s8, ...], DRUM_KEYS] = (0,) * DRUM_KEYS
    releases: Annotated[tuple[u16, ...], DRUM_KEYS] = (0,) * DRUM_KEYS


@dataclass(slots=True)
class Envelope:
    points: list[EnvelopePoint] = field(default_factory=list)


@dataclass(slots=True)
class Oscillator:
    target: int = TARGET_VOLUME
    rate: float = 1.0
    attack: Envelope | None = None
    release: Envelope | None = None
    width: float = 1.0
    vertex: float = 0.0


@dataclass(slots=True)
class KeyRegion:
    key: int = 127
    velocities: list[VelocityRegion] = field(default_factory=list)


@dataclass(slots=True)
class Instrument:
    flag: int = 0
    volume: float = 1.0
    pitch: float = 1.0
    oscillators: list[Oscillator | None] = field(default_factory=lambda: [None] * SLOTS)
    rands: list[Rand | None] = field(default_factory=lambda: [None] * SLOTS)
    senses: list[Sense | None] = field(default_factory=lambda: [None] * SLOTS)
    key_regions: list[KeyRegion] = field(default_factory=list)


@dataclass(slots=True)
class PercussionKey:
    volume: float = 1.0
    pitch: float = 1.0
    rands: list[Rand | None] = field(default_factory=lambda: [None] * SLOTS)
    velocities: list[VelocityRegion] = field(default_factory=list)


@dataclass(slots=True)
class DrumSet:
    keys: list[PercussionKey | None] = field(default_factory=lambda: [None] * DRUM_KEYS)
    pans: tuple[int, ...] | None = (64,) * DRUM_KEYS
    releases: tuple[int, ...] | None = (0,) * DRUM_KEYS


Program = Instrument | DrumSet


@dataclass(slots=True)
class Ibnk0:
    bank_id: int = 0
    envelopes: list[Envelope] = field(default_factory=list)
    oscillators: list[Oscillator] = field(default_factory=list)
    rands: list[Rand] = field(default_factory=list)
    senses: list[Sense] = field(default_factory=list)
    programs: list[Program | None] = field(default_factory=list)


def version_of(data: Buffer) -> int:
    if not is_ibnk(data) or len(data) < HEADER_SIZE:
        raise FormatError("not an IBNK", code="bad-magic", where="the file header")

    reader = BinaryReader(data, ByteOrder.BIG)
    version: int = reader.unpack_at(0, HEADER_FORMAT)[3]
    return version


R = TypeVar("R")
S = TypeVar("S", bound=Struct)


@dataclass(slots=True)
class _Reading:
    reader: BinaryReader
    found: dict[str, dict[int, object]] = field(default_factory=lambda: {kind: {} for kind in GROUP_ALIGNMENTS})

    def known(self, kind: str, offset: int, cls: type[R]) -> R | None:
        record = self.found[kind].get(offset)
        return record if isinstance(record, cls) else None

    def keep(self, kind: str, offset: int, record: R) -> R:
        self.found[kind][offset] = record
        return record


def read(data: Buffer) -> Ibnk0:
    reader = BinaryReader(data, ByteOrder.BIG)
    bank_id = _read_header(reader)
    reading = _Reading(reader)
    offsets = reader.unpack_at(HEADER_SIZE + len(BANK_TAG), f"{PROGRAM_COUNT}I")
    programs: list[Program | None] = []
    for number, offset in enumerate(offsets):
        programs.append(_read_program(reading, number, offset))

    found = reading.found
    bank = Ibnk0(
        bank_id,
        _in_file_order(found[ENVELOPES], Envelope),
        _in_file_order(found[OSCILLATORS], Oscillator),
        _in_file_order(found[RANDS], Rand),
        _in_file_order(found[SENSES], Sense),
        programs,
    )

    if write(bank) != bytes(data):
        raise UnsupportedError("ibnks of version 0 laid out otherwise aren't supported")

    return bank


def _read_header(reader: BinaryReader) -> int:
    version = version_of(reader.data)
    if version != VERSION:
        raise UnsupportedError(f"ibnks of version {version} aren't read as version 0", code="unknown-version")

    _, size, bank_id, _, reserved = reader.unpack_at(0, HEADER_FORMAT)
    reader.check(0, TABLE_END)

    if any(reserved):
        raise UnsupportedError(
            "ibnks with reserved bytes that aren't zero aren't supported", code="bad-value", where="the file header"
        )

    if size != reader.size:
        raise FormatError(
            f"the IBNK says it's {size} bytes, but has {reader.size}",
            code="truncated" if size > reader.size else "bad-layout",
        )

    if reader.bytes_at(HEADER_SIZE, len(BANK_TAG)) != BANK_TAG:
        raise FormatError("the IBNK of version 0 has no BANK", offset=HEADER_SIZE, code="missing-section")

    bank_number: int = bank_id
    return bank_number


def _read_program(reading: _Reading, number: int, offset: int) -> Program | None:
    if offset == NO_OFFSET:
        return None

    tag = reading.reader.bytes_at(offset, len(INST_TAG))
    if number in INSTRUMENT_PROGRAMS and tag == INST_TAG:
        return _read_instrument(reading, offset)

    if number in DRUM_SET_PROGRAMS and tag in (PER2_TAG, PERC_TAG):
        return _read_drum_set(reading, offset)

    if number in VOICE_PROGRAMS:
        raise UnsupportedError(f"ibnks with a voice as program 0x{number:X} aren't supported", offset=offset)

    raise FormatError(f"program 0x{number:X} of the IBNK is a {tag!r} record", offset=offset, code="bad-reference")


def _read_instrument(reading: _Reading, offset: int) -> Instrument:
    known = reading.known(INSTRUMENTS, offset, Instrument)
    if known is not None:
        return known

    reader = reading.reader
    record = _InstRecord.read(reader, offset)
    instrument = Instrument(record.flag, record.volume, record.pitch)
    instrument.oscillators = [_read_oscillator(reading, at) for at in record.oscillators]
    instrument.rands = [_read_fixed(reading, RANDS, at, Rand) for at in record.rands]
    instrument.senses = [_read_fixed(reading, SENSES, at, Sense) for at in record.senses]
    start = offset + size_of(_InstRecord)
    for region_offset in _read_offsets(reader, start, record.key_region_count):
        instrument.key_regions.append(_read_key_region(reading, region_offset))

    return reading.keep(INSTRUMENTS, offset, instrument)


def _read_key_region(reading: _Reading, offset: int) -> KeyRegion:
    known = reading.known(KEY_REGIONS, offset, KeyRegion)
    if known is not None:
        return known

    record = _KeyRegionRecord.read(reading.reader, offset)
    start = offset + size_of(_KeyRegionRecord)
    velocities = _read_velocities(reading, start, record.velocity_count)
    region = KeyRegion(record.key, velocities)
    return reading.keep(KEY_REGIONS, offset, region)


def _read_drum_set(reading: _Reading, offset: int) -> DrumSet:
    known = reading.known(DRUM_SETS, offset, DrumSet)
    if known is not None:
        return known

    reader = reading.reader
    drum_set = DrumSet(pans=None, releases=None)
    record: _PercRecord | _Per2Record
    if reader.bytes_at(offset, len(PER2_TAG)) == PER2_TAG:
        record = _Per2Record.read(reader, offset)
        drum_set.pans, drum_set.releases = record.pans, record.releases
    else:
        record = _PercRecord.read(reader, offset)

    drum_set.keys = [_read_percussion_key(reading, at) for at in record.keys]
    return reading.keep(DRUM_SETS, offset, drum_set)


def _read_percussion_key(reading: _Reading, offset: int) -> PercussionKey | None:
    if offset == NO_OFFSET:
        return None

    known = reading.known(PERCUSSION_KEYS, offset, PercussionKey)
    if known is not None:
        return known

    record = _PercussionKeyRecord.read(reading.reader, offset)
    key = PercussionKey(record.volume, record.pitch)
    key.rands = [_read_fixed(reading, RANDS, at, Rand) for at in record.rands]
    start = offset + size_of(_PercussionKeyRecord)
    key.velocities = _read_velocities(reading, start, record.velocity_count)
    return reading.keep(PERCUSSION_KEYS, offset, key)


def _read_oscillator(reading: _Reading, offset: int) -> Oscillator | None:
    if offset == NO_OFFSET:
        return None

    known = reading.known(OSCILLATORS, offset, Oscillator)
    if known is not None:
        return known

    record = _OscillatorRecord.read(reading.reader, offset)
    oscillator = Oscillator(
        record.target,
        record.rate,
        _read_envelope(reading, record.attack_envelope),
        _read_envelope(reading, record.release_envelope),
        record.width,
        record.vertex,
    )
    return reading.keep(OSCILLATORS, offset, oscillator)


def _read_envelope(reading: _Reading, offset: int) -> Envelope | None:
    if offset == NO_OFFSET:
        return None

    known = reading.known(ENVELOPES, offset, Envelope)
    if known is not None:
        return known

    envelope = Envelope()
    position = offset
    while not envelope.points or envelope.points[-1].mode < FIRST_END_MODE:
        envelope.points.append(EnvelopePoint.read(reading.reader, position))
        position += POINT_SIZE

    return reading.keep(ENVELOPES, offset, envelope)


def _read_fixed(reading: _Reading, kind: str, offset: int, cls: type[S]) -> S | None:
    if offset == NO_OFFSET:
        return None

    known = reading.known(kind, offset, cls)
    if known is not None:
        return known

    return reading.keep(kind, offset, cls.read(reading.reader, offset))


def _read_velocities(reading: _Reading, position: int, count: int) -> list[VelocityRegion]:
    regions = []
    for offset in _read_offsets(reading.reader, position, count):
        region = _read_fixed(reading, VELOCITY_REGIONS, offset, VelocityRegion)
        if region is None:
            raise FormatError("a velocity region of the IBNK is missing", offset=position, code="bad-reference")

        regions.append(region)

    return regions


def _read_offsets(reader: BinaryReader, position: int, count: int) -> list[int]:
    return [offset for (offset,) in reader.unpack_records_at(position, "I", count)]


def _in_file_order(found: dict[int, object], cls: type[R]) -> list[R]:
    return [record for _, record in sorted(found.items()) if isinstance(record, cls)]


@dataclass(slots=True)
class _Layout:
    records: dict[str, list[object]] = field(default_factory=lambda: {kind: [] for kind in GROUP_ALIGNMENTS})

    offsets: dict[int, int] = field(default_factory=dict)
    size: int = 0

    def add(self, kind: str, record: object) -> bool:
        if id(record) in self.offsets:
            return False

        self.offsets[id(record)] = NO_OFFSET
        self.records[kind].append(record)
        return True

    def offset_of(self, record: object | None, what: str) -> int:
        if record is None:
            return NO_OFFSET

        offset = self.offsets.get(id(record))
        if offset is None:
            raise WriteError(f"an IBNK names {what} that isn't one of the bank's")

        return offset


def write(bank: Ibnk0) -> bytes:
    if len(bank.programs) > PROGRAM_COUNT:
        raise WriteError(f"ibnks have {PROGRAM_COUNT} programs, not {len(bank.programs)}")

    for number, program in enumerate(bank.programs):
        if isinstance(program, Instrument) and number not in INSTRUMENT_PROGRAMS:
            raise WriteError(f"version 0 program {number} cannot hold an instrument")
        if isinstance(program, DrumSet) and number not in DRUM_SET_PROGRAMS:
            raise WriteError(f"version 0 program {number} cannot hold a drum set")

    layout = _layout(bank)
    writer = BinaryWriter(ByteOrder.BIG)
    writer.write(MAGIC)
    writer.pack("III", layout.size, bank.bank_id, VERSION)
    writer.zeros(RESERVED_SIZE)
    writer.write(BANK_TAG)
    programs = list(bank.programs) + [None] * (PROGRAM_COUNT - len(bank.programs))
    for program in programs:
        writer.u32(layout.offset_of(program, "a program"))

    for kind, records in layout.records.items():
        for record in records:
            writer.zeros(layout.offsets[id(record)] - writer.pos)
            _write_record(writer, layout, kind, record)

    writer.zeros(layout.size - writer.pos)
    return writer.getvalue()


def _layout(bank: Ibnk0) -> _Layout:
    layout = _Layout()
    for kind, pool in (
        (ENVELOPES, bank.envelopes),
        (OSCILLATORS, bank.oscillators),
        (RANDS, bank.rands),
        (SENSES, bank.senses),
    ):
        for pooled in pool:
            layout.add(kind, pooled)

    for program in bank.programs:
        if isinstance(program, Instrument):
            _add_instrument(layout, program)
        elif isinstance(program, DrumSet):
            _add_drum_set(layout, program)
        elif program is not None:
            raise WriteError(f"ibnk programs are instruments or drum sets, not {program!r}")

    end = TABLE_END
    for kind, records in layout.records.items():
        position = align_up(end, GROUP_ALIGNMENTS[kind])
        for record in records:
            layout.offsets[id(record)] = position
            size = _record_size(kind, record)
            end = position + size
            position += align_up(size, RECORD_STRIDES[kind])

    layout.size = align_up(end, ALIGNMENT)
    return layout


def _add_instrument(layout: _Layout, instrument: Instrument) -> None:
    if not layout.add(INSTRUMENTS, instrument):
        return

    for region in instrument.key_regions:
        if layout.add(KEY_REGIONS, region):
            for velocity in region.velocities:
                layout.add(VELOCITY_REGIONS, velocity)


def _add_drum_set(layout: _Layout, drum_set: DrumSet) -> None:
    if not layout.add(DRUM_SETS, drum_set):
        return

    for key in drum_set.keys:
        if key is not None and layout.add(PERCUSSION_KEYS, key):
            for velocity in key.velocities:
                layout.add(VELOCITY_REGIONS, velocity)


def _record_size(kind: str, record: object) -> int:
    if isinstance(record, Envelope):
        return len(record.points) * POINT_SIZE

    if isinstance(record, KeyRegion):
        return size_of(_KeyRegionRecord) + len(record.velocities) * OFFSET_SIZE

    if isinstance(record, Instrument):
        return size_of(_InstRecord) + len(record.key_regions) * OFFSET_SIZE

    if isinstance(record, PercussionKey):
        return size_of(_PercussionKeyRecord) + len(record.velocities) * OFFSET_SIZE

    if isinstance(record, DrumSet):
        return size_of(_PercRecord if record.pans is None else _Per2Record)

    if isinstance(record, Oscillator):
        return size_of(_OscillatorRecord)

    if isinstance(record, Struct):
        return size_of(type(record))

    raise WriteError(f"ibnks have no {kind} like {record!r}")


def _write_record(writer: BinaryWriter, layout: _Layout, kind: str, record: object) -> None:
    if isinstance(record, Envelope):
        _write_envelope(writer, record)
    elif isinstance(record, Oscillator):
        _write_oscillator(writer, layout, record)
    elif isinstance(record, KeyRegion):
        _KeyRegionRecord(record.key, len(record.velocities)).write(writer)
        _write_offsets(writer, layout, record.velocities, "a velocity region")
    elif isinstance(record, Instrument):
        _write_instrument(writer, layout, record)
    elif isinstance(record, PercussionKey):
        rands = _slot_offsets(layout, record.rands, "a Rand record")
        count = len(record.velocities)
        _PercussionKeyRecord(record.volume, record.pitch, rands, count).write(writer)
        _write_offsets(writer, layout, record.velocities, "a velocity region")
    elif isinstance(record, DrumSet):
        _write_drum_set(writer, layout, record)
    elif isinstance(record, Struct):
        record.write(writer)
    else:
        raise WriteError(f"ibnks have no {kind} like {record!r}")


def _write_envelope(writer: BinaryWriter, envelope: Envelope) -> None:
    points = envelope.points
    ends = [point.mode >= FIRST_END_MODE for point in points]
    if not points or not ends[-1] or any(ends[:-1]):
        raise WriteError("an envelope ends with its only point of mode 0x0B or more")

    for point in points:
        point.write(writer)


def _write_oscillator(writer: BinaryWriter, layout: _Layout, osc: Oscillator) -> None:
    _OscillatorRecord(
        osc.target,
        osc.rate,
        layout.offset_of(osc.attack, "an envelope"),
        layout.offset_of(osc.release, "an envelope"),
        osc.width,
        osc.vertex,
    ).write(writer)


def _write_instrument(writer: BinaryWriter, layout: _Layout, instrument: Instrument) -> None:
    _InstRecord(
        instrument.flag,
        instrument.volume,
        instrument.pitch,
        _slot_offsets(layout, instrument.oscillators, "an oscillator"),
        _slot_offsets(layout, instrument.rands, "a Rand record"),
        _slot_offsets(layout, instrument.senses, "a Sense record"),
        len(instrument.key_regions),
    ).write(writer)
    _write_offsets(writer, layout, instrument.key_regions, "a key region")


def _write_drum_set(writer: BinaryWriter, layout: _Layout, drum_set: DrumSet) -> None:
    if len(drum_set.keys) != DRUM_KEYS:
        raise WriteError(f"drum sets have {DRUM_KEYS} keys, not {len(drum_set.keys)}")

    keys = tuple(layout.offset_of(key, "a drum key") for key in drum_set.keys)
    if drum_set.pans is None or drum_set.releases is None:
        if drum_set.pans is not None or drum_set.releases is not None:
            raise WriteError("a drum set stores both its pans and its releases, or neither")

        _PercRecord(keys).write(writer)
    else:
        _Per2Record(keys, drum_set.pans, drum_set.releases).write(writer)


def _slot_offsets(layout: _Layout, records: Sequence[object | None], what: str) -> tuple[int, ...]:
    if len(records) != SLOTS:
        count = len(records)
        raise WriteError(f"ibnk {what} requires {SLOTS} slots, got {count}")

    return tuple(layout.offset_of(record, what) for record in records)


def _write_offsets(writer: BinaryWriter, layout: _Layout, records: Sequence[object], what: str) -> None:
    for record in records:
        writer.u32(layout.offset_of(record, what))
