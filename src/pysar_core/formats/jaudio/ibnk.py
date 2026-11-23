"""Read and write chunk-based JAudio instrument banks.

read() loads version 1 IBNK chunks into shared instruments and effect records. write() assigns record offsets and
rebuilds their references. Version 0 layouts belong to ibnk0.
"""

import struct
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import TypeVar

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, align_up
from pysar_core.binary.structs import Reserved, Struct, f32, s16, size_of, u8, u16, u32
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats.jaudio.common import ALIGNMENT, OFFSET_SIZE, Tag, check_tag, check_zeros
from pysar_core.platform import ByteOrder

MAGIC = b"IBNK"
VERSION = 1

HEADER_FORMAT = "4sIII16s"
HEADER_SIZE = 0x20
RESERVED_SIZE = 16

SIZE_BIAS = 8

CHUNK_FORMAT = "4sI"
CHUNK_HEADER_SIZE = 8
CHUNK_ALIGNMENT = 4
CHUNK_TAGS = (b"ENVT", b"OSCT", b"RAND", b"SENS", b"INST", b"PMAP", b"PERC", b"LIST")
INST_TAG = b"Inst"
PMAP_TAG = b"Pmap"
PERC_TAG = b"Perc"
NO_OFFSET = 0

KEY_REGION_FORMAT = "B3sI"
KEY_REGION_SIZE = struct.calcsize(">" + KEY_REGION_FORMAT)

PMAP_FORMAT = "ffB1sH"
PMAP_FIELDS_SIZE = struct.calcsize(">" + PMAP_FORMAT)
LEVELS_FORMAT = "ff"
LEVELS_SIZE = struct.calcsize(">" + LEVELS_FORMAT)

TARGET_VOLUME = 0
TARGET_PITCH = 1
TARGET_PAN = 2
TARGET_FXMIX = 3
TARGET_DOLBY = 4

SENSE_VELOCITY = 1
SENSE_KEY = 2

FIRST_END_MODE = 0x0B
MODE_LOOP = 0x0D
MODE_HOLD = 0x0E
MODE_STOP = 0x0F


class EnvelopePoint(Struct, size=0x06):
    mode: s16 = 0
    time: s16 = 0
    value: s16 = 0


class Oscillator(Struct, size=0x1C):
    tag = Tag(b"Osci")
    target: u8 = TARGET_VOLUME
    padding = Reserved(3)
    rate: f32 = 1.0
    attack_envelope: u32 = 0
    release_envelope: u32 = 0
    scale: f32 = 1.0
    vertex: f32 = 0.0


class Rand(Struct, size=0x10):
    tag = Tag(b"Rand")
    target: u8 = TARGET_VOLUME
    padding = Reserved(3)
    base: f32 = 1.0
    range: f32 = 0.0


class Sense(Struct, size=0x10):
    tag = Tag(b"Sens")
    target: u8 = TARGET_VOLUME
    sense_type: u8 = SENSE_VELOCITY
    max_point: u8 = 0
    padding = Reserved(1)
    start_level: f32 = 1.0
    end_level: f32 = 1.0


class VelocityRegion(Struct, size=0x10):
    velocity: u8 = 127
    padding = Reserved(3)
    wsys_id: u16 = 0
    wave_id: u16 = 0
    volume: f32 = 1.0
    pitch: f32 = 1.0


Effect = Rand | Sense


@dataclass(slots=True)
class KeyRegion:
    key: int = 127
    velocities: list[VelocityRegion] = field(default_factory=list)


@dataclass(slots=True)
class Instrument:
    oscillators: list[Oscillator] = field(default_factory=list)
    effects: list[Effect] = field(default_factory=list)
    key_regions: list[KeyRegion] = field(default_factory=list)
    volume: float = 1.0
    pitch: float = 1.0


@dataclass(slots=True)
class PercussionKey:
    volume: float = 1.0
    pitch: float = 1.0
    pan: int = 64
    release: int = 0
    effects: list[Effect] = field(default_factory=list)
    velocities: list[VelocityRegion] = field(default_factory=list)


@dataclass(slots=True)
class DrumSet:
    keys: list[PercussionKey | None] = field(default_factory=list)


Program = Instrument | DrumSet
R = TypeVar("R")
S = TypeVar("S", bound=Struct)


@dataclass(slots=True)
class Ibnk:
    bank_id: int = 0
    envelope_points: list[EnvelopePoint] = field(default_factory=list)
    oscillators: list[Oscillator] = field(default_factory=list)
    rands: list[Rand] = field(default_factory=list)
    senses: list[Sense] = field(default_factory=list)
    instruments: list[Instrument] = field(default_factory=list)
    percussion_keys: list[PercussionKey] = field(default_factory=list)
    drum_sets: list[DrumSet] = field(default_factory=list)
    programs: list[Program | None] = field(default_factory=list)

    def envelope(self, offset: int) -> list[EnvelopePoint]:
        point_size = size_of(EnvelopePoint)
        end = len(self.envelope_points) * point_size
        if offset % point_size or not 0 <= offset < end:
            raise ValueError(f"no envelope starts at 0x{offset:X}")

        points = []
        for point in self.envelope_points[offset // point_size :]:
            points.append(point)
            if point.mode >= FIRST_END_MODE:
                break

        return points


def is_ibnk(data: Buffer) -> bool:
    return bytes(data[: len(MAGIC)]) == MAGIC


def bank_number(data: Buffer) -> int:
    if not is_ibnk(data):
        raise FormatError("not an IBNK: it doesn't start with IBNK", code="bad-magic", where="the file header")

    reader = BinaryReader(data, ByteOrder.BIG)
    number: int = reader.unpack_at(0, HEADER_FORMAT)[2]
    return number


@dataclass(slots=True)
class _Reading:
    reader: BinaryReader
    bank: Ibnk
    effects: dict[int, Effect] = field(default_factory=dict)
    percussion_keys: dict[int, PercussionKey] = field(default_factory=dict)
    programs: dict[int, Program] = field(default_factory=dict)


def read(data: Buffer) -> Ibnk:
    if not is_ibnk(data):
        raise FormatError("not an IBNK: it doesn't start with IBNK", code="bad-magic", where="the file header")

    reader = BinaryReader(data, ByteOrder.BIG)
    _, size, bank_id, version, reserved = reader.unpack_at(0, HEADER_FORMAT)
    if version != VERSION:
        raise UnsupportedError(f"ibnks of version {version} aren't supported", code="unknown-version")

    if any(reserved):
        raise UnsupportedError(
            "ibnks with reserved bytes that aren't zero aren't supported", code="bad-value", where="the file header"
        )

    if size + SIZE_BIAS != reader.size:
        raise FormatError(
            f"the IBNK says it's {size + SIZE_BIAS} bytes, but has {reader.size}",
            code="truncated" if size + SIZE_BIAS > reader.size else "bad-layout",
        )

    envt, osct, rand, sens, inst, pmap, perc, listing = _read_chunks(reader)
    bank = Ibnk(bank_id)
    reading = _Reading(reader, bank)
    bank.envelope_points = _read_points(reader, envt)
    bank.oscillators = _read_fixed(reader, osct, Oscillator)
    bank.rands = _read_fixed(reader, rand, Rand, reading.effects)
    bank.senses = _read_fixed(reader, sens, Sense, reading.effects)
    for offset, instrument in _read_records(reading, inst, _read_inst):
        reading.programs[offset] = instrument
        bank.instruments.append(instrument)

    for offset, key in _read_records(reading, pmap, _read_pmap):
        reading.percussion_keys[offset] = key
        bank.percussion_keys.append(key)

    for offset, drum_set in _read_records(reading, perc, _read_perc):
        reading.programs[offset] = drum_set
        bank.drum_sets.append(drum_set)

    bank.programs = _read_programs(reading, listing)
    return bank


def _read_chunks(reader: BinaryReader) -> list[tuple[int, int]]:
    chunks = []
    position = HEADER_SIZE
    for expected in CHUNK_TAGS:
        tag, size = reader.unpack_at(position, CHUNK_FORMAT)
        if tag != expected:
            raise UnsupportedError(
                f"ibnks with a {tag!r} chunk instead of {expected!r} aren't supported",
                offset=position,
                code="bad-layout",
            )

        body = position + CHUNK_HEADER_SIZE
        reader.check(body, size)
        chunks.append((body, size))
        position = align_up(body + size, CHUNK_ALIGNMENT)
        check_zeros(reader, body + size, position, "IBNK")

    check_zeros(reader, position, reader.size, "IBNK")
    if align_up(position, ALIGNMENT) != reader.size:
        raise UnsupportedError("ibnks with more zeros after their chunks aren't supported", code="bad-layout")

    return chunks


def _read_points(reader: BinaryReader, chunk: tuple[int, int]) -> list[EnvelopePoint]:
    body, size = chunk
    point_size = size_of(EnvelopePoint)
    if size % point_size:
        raise FormatError("the envelopes of the IBNK don't end with a whole point", offset=body, code="bad-layout")

    count = size // point_size
    return [EnvelopePoint.read(reader, body + i * point_size) for i in range(count)]


def _read_fixed(
    reader: BinaryReader, chunk: tuple[int, int], cls: type[S], found: dict[int, Effect] | None = None
) -> list[S]:
    body, size = chunk
    count = reader.u32_at(body)
    record_size = size_of(cls)
    if size != OFFSET_SIZE + count * record_size:
        raise FormatError(
            f"the {cls.__name__} records of the IBNK don't fill their chunk", offset=body, code="bad-count"
        )

    records = []
    for index in range(count):
        offset = body + OFFSET_SIZE + index * record_size
        record = cls.read(reader, offset)
        if found is not None and isinstance(record, Rand | Sense):
            found[offset] = record

        records.append(record)

    return records


def _read_records(
    reading: _Reading, chunk: tuple[int, int], read_one: Callable[[_Reading, int], tuple[R, int]]
) -> list[tuple[int, R]]:
    body, size = chunk
    count = reading.reader.u32_at(body)
    records = []
    position = body + OFFSET_SIZE
    for _ in range(count):
        record, end = read_one(reading, position)
        records.append((position, record))
        position = end

    if position != body + size:
        raise UnsupportedError("ibnk records do not fill their chunk exactly", offset=body, code="bad-layout")

    return records


def _read_inst(reading: _Reading, offset: int) -> tuple[Instrument, int]:
    reader = reading.reader
    check_tag(reader, offset, INST_TAG)
    indices, position = _read_numbers(reader, offset + len(INST_TAG))
    oscillators = reading.bank.oscillators
    if any(index >= len(oscillators) for index in indices):
        raise FormatError("an instrument of the IBNK has no such oscillator", offset=offset, code="bad-reference")

    instrument = Instrument([oscillators[index] for index in indices])
    instrument.effects, position = _read_effects(reading, position)
    (count,) = reader.unpack_at(position, "I")
    position += OFFSET_SIZE
    for _ in range(count):
        key, reserved, velocity_count = reader.unpack_at(position, KEY_REGION_FORMAT)
        if any(reserved):
            raise UnsupportedError(
                "ibnk key regions with reserved bytes that aren't zero aren't supported",
                offset=position,
                code="bad-value",
            )

        position += KEY_REGION_SIZE
        velocities, position = _read_velocities(reader, position, velocity_count)
        instrument.key_regions.append(KeyRegion(key, velocities))

    instrument.volume, instrument.pitch = reader.unpack_at(position, LEVELS_FORMAT)
    return instrument, position + LEVELS_SIZE


def _read_pmap(reading: _Reading, offset: int) -> tuple[PercussionKey, int]:
    reader = reading.reader
    check_tag(reader, offset, PMAP_TAG)
    position = offset + len(PMAP_TAG)
    volume, pitch, pan, reserved, release = reader.unpack_at(position, PMAP_FORMAT)
    if any(reserved):
        raise UnsupportedError(
            "ibnk Pmap records with a reserved byte that isn't zero aren't supported", offset=offset, code="bad-value"
        )

    key = PercussionKey(volume, pitch, pan, release)
    position += PMAP_FIELDS_SIZE
    key.effects, position = _read_effects(reading, position)
    (count,) = reader.unpack_at(position, "I")
    key.velocities, position = _read_velocities(reader, position + OFFSET_SIZE, count)
    return key, position


def _read_perc(reading: _Reading, offset: int) -> tuple[DrumSet, int]:
    reader = reading.reader
    check_tag(reader, offset, PERC_TAG)
    offsets, position = _read_numbers(reader, offset + len(PERC_TAG))
    drum_set = DrumSet()
    for key_offset in offsets:
        key = None
        if key_offset != NO_OFFSET:
            key = reading.percussion_keys.get(key_offset)
            if key is None:
                raise UnsupportedError(
                    "a drum set of the IBNK names a key that isn't a Pmap record",
                    offset=key_offset,
                    code="bad-reference",
                )

        drum_set.keys.append(key)

    return drum_set, position


def _read_programs(reading: _Reading, chunk: tuple[int, int]) -> list[Program | None]:
    body, size = chunk
    offsets, end = _read_numbers(reading.reader, body)
    if end != body + size:
        raise FormatError("the program table of the IBNK doesn't fill its chunk", code="bad-layout")

    programs: list[Program | None] = []
    for offset in offsets:
        program = None
        if offset != NO_OFFSET:
            program = reading.programs.get(offset)
            if program is None:
                raise UnsupportedError(
                    "a program of the IBNK isn't an Inst or Perc record", offset=offset, code="bad-reference"
                )

        programs.append(program)

    return programs


def _read_effects(reading: _Reading, position: int) -> tuple[list[Effect], int]:
    offsets, end = _read_numbers(reading.reader, position)
    effects = []
    for offset in offsets:
        effect = reading.effects.get(offset)
        if effect is None:
            raise UnsupportedError(
                "an effect of the IBNK isn't a Rand or Sens record", offset=offset, code="bad-reference"
            )

        effects.append(effect)

    return effects, end


def _read_numbers(reader: BinaryReader, position: int) -> tuple[list[int], int]:
    (count,) = reader.unpack_at(position, "I")
    start = position + OFFSET_SIZE
    numbers = [number for (number,) in reader.unpack_records_at(start, "I", count)]
    return numbers, start + count * OFFSET_SIZE


def _read_velocities(reader: BinaryReader, position: int, count: int) -> tuple[list[VelocityRegion], int]:
    region_size = size_of(VelocityRegion)
    regions = [VelocityRegion.read(reader, position + i * region_size) for i in range(count)]
    return regions, position + count * region_size


@dataclass(slots=True)
class _Writing:
    writer: BinaryWriter
    offsets: dict[int, int] = field(default_factory=dict)

    def offset_of(self, record: object, what: str) -> int:
        offset = self.offsets.get(id(record))
        if offset is None:
            raise WriteError(f"an IBNK names {what} that isn't one of the bank's")

        return offset


def write(bank: Ibnk) -> bytes:
    bank = complete(bank)
    writer = BinaryWriter(ByteOrder.BIG)
    writing = _Writing(writer)
    writer.write(MAGIC)
    size = writer.reserve("I")
    writer.pack("II16s", bank.bank_id, VERSION, bytes(RESERVED_SIZE))
    with _chunk(writer, b"ENVT"):
        for point in bank.envelope_points:
            point.write(writer)

    with _chunk(writer, b"OSCT"):
        _write_fixed(writing, bank.oscillators)

    for tag, effects in ((b"RAND", bank.rands), (b"SENS", bank.senses)):
        with _chunk(writer, tag):
            _write_fixed(writing, effects)

    _write_programs(writing, bank)

    writer.align(ALIGNMENT)
    writer.fill(size, writer.pos - SIZE_BIAS)
    return writer.getvalue()


def complete(bank: Ibnk) -> Ibnk:
    lists: dict[str, list[object]] = {
        "instruments": list(bank.instruments),
        "drum_sets": list(bank.drum_sets),
        "percussion_keys": list(bank.percussion_keys),
        "oscillators": list(bank.oscillators),
        "rands": list(bank.rands),
        "senses": list(bank.senses),
    }
    known = {id(record) for records in lists.values() for record in records}
    added = False

    def reach(name: str, record: object) -> None:
        nonlocal added
        if id(record) not in known:
            known.add(id(record))
            lists[name].append(record)
            added = True

    for program in bank.programs:
        if isinstance(program, Instrument):
            reach("instruments", program)
        elif isinstance(program, DrumSet):
            reach("drum_sets", program)

    for drum_set in lists["drum_sets"]:
        assert isinstance(drum_set, DrumSet)
        for key in drum_set.keys:
            if key is not None:
                reach("percussion_keys", key)

    shaped: list[Instrument | PercussionKey] = [
        *(each for each in lists["instruments"] if isinstance(each, Instrument)),
        *(each for each in lists["percussion_keys"] if isinstance(each, PercussionKey)),
    ]
    for record in shaped:
        if isinstance(record, Instrument):
            for oscillator in record.oscillators:
                reach("oscillators", oscillator)

        for effect in record.effects:
            reach("rands" if isinstance(effect, Rand) else "senses", effect)

    if not added:
        return bank

    completed: Ibnk = replace(bank, **lists)  # type: ignore[arg-type]
    return completed


def _write_programs(writing: _Writing, bank: Ibnk) -> None:
    writer = writing.writer
    oscillator_indices = {id(oscillator): i for i, oscillator in enumerate(bank.oscillators)}
    with _chunk(writer, b"INST"):
        writer.u32(len(bank.instruments))
        for instrument in bank.instruments:
            writing.offsets[id(instrument)] = writer.pos
            _write_inst(writing, instrument, oscillator_indices)

    with _chunk(writer, b"PMAP"):
        writer.u32(len(bank.percussion_keys))
        for key in bank.percussion_keys:
            writing.offsets[id(key)] = writer.pos
            _write_pmap(writing, key)

    with _chunk(writer, b"PERC"):
        writer.u32(len(bank.drum_sets))
        for drum_set in bank.drum_sets:
            writing.offsets[id(drum_set)] = writer.pos
            writer.write(PERC_TAG)
            keys = [_optional_offset(writing, key, "a drum key") for key in drum_set.keys]
            _write_numbers(writer, keys)

    with _chunk(writer, b"LIST"):
        programs = [_optional_offset(writing, program, "a program") for program in bank.programs]
        _write_numbers(writer, programs)


@contextmanager
def _chunk(writer: BinaryWriter, tag: bytes) -> Iterator[None]:
    writer.write(tag)
    size = writer.reserve("I")
    body = writer.pos
    yield
    writer.fill(size, writer.pos - body)
    writer.align(CHUNK_ALIGNMENT)


def _write_fixed(writing: _Writing, records: list[Oscillator] | list[Rand] | list[Sense]) -> None:
    writing.writer.u32(len(records))
    for record in records:
        writing.offsets[id(record)] = writing.writer.pos
        record.write(writing.writer)


def _write_inst(writing: _Writing, instrument: Instrument, oscillators: dict[int, int]) -> None:
    writer = writing.writer
    writer.write(INST_TAG)
    try:
        _write_numbers(writer, [oscillators[id(oscillator)] for oscillator in instrument.oscillators])
    except KeyError as error:
        raise WriteError("an instrument's oscillator isn't one of the bank's") from error

    _write_effects(writing, instrument.effects)
    writer.u32(len(instrument.key_regions))
    for region in instrument.key_regions:
        writer.pack(KEY_REGION_FORMAT, region.key, bytes(3), len(region.velocities))
        for velocity in region.velocities:
            velocity.write(writer)

    writer.pack(LEVELS_FORMAT, instrument.volume, instrument.pitch)


def _write_pmap(writing: _Writing, key: PercussionKey) -> None:
    writer = writing.writer
    writer.write(PMAP_TAG)
    writer.pack(PMAP_FORMAT, key.volume, key.pitch, key.pan, bytes(1), key.release)
    _write_effects(writing, key.effects)
    writer.u32(len(key.velocities))
    for velocity in key.velocities:
        velocity.write(writer)


def _write_effects(writing: _Writing, effects: list[Effect]) -> None:
    _write_numbers(writing.writer, [writing.offset_of(effect, "an effect") for effect in effects])


def _optional_offset(writing: _Writing, record: object | None, what: str) -> int:
    return NO_OFFSET if record is None else writing.offset_of(record, what)


def _write_numbers(writer: BinaryWriter, numbers: list[int]) -> None:
    writer.u32(len(numbers))
    for number in numbers:
        writer.u32(number)
