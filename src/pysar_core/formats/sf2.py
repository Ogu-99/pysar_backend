"""Decode and encode SoundFont 2 banks.

read_sf2() loads preset records and sample data. write_sf2() appends the format's terminal records.
The convert.soundfont package maps these file records to game instruments.

Stored generator amounts are unsigned 16-bit values. signed() interprets signed amounts.
A leading zone without an instrument or sample reference provides defaults for the remaining zones.
"""

from array import array
from collections.abc import Sequence
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Annotated, Any, TypeVar

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer
from pysar_core.binary.structs import Kind, ReadContext, Struct, WriteContext, s8, s16, size_of, u8, u16, u32
from pysar_core.codec import pcm
from pysar_core.codec.audio import SampleArray
from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.formats import riff
from pysar_core.platform import ByteOrder

VERSION = (2, 1)

COMPRESSED_VERSION = 3
NAME_SIZE = 20
DEFAULT_NAME = "SoundFont"

SAMPLE_PADDING = 46

SAMPLE_MONO = 1
SAMPLE_RIGHT = 2
SAMPLE_LEFT = 4
SAMPLE_ROM = 0x8000

NO_LOOP = 0
LOOP_CONTINUOUSLY = 1
LOOP_UNTIL_RELEASE = 3

GEN_START_ADDRS_OFFSET = 0
GEN_END_ADDRS_OFFSET = 1
GEN_STARTLOOP_ADDRS_OFFSET = 2
GEN_ENDLOOP_ADDRS_OFFSET = 3
GEN_START_ADDRS_COARSE_OFFSET = 4
GEN_VIB_LFO_TO_PITCH = 6
GEN_INITIAL_FILTER_FC = 8
GEN_END_ADDRS_COARSE_OFFSET = 12
GEN_PAN = 17
GEN_FREQ_VIB_LFO = 24
GEN_ATTACK_VOL_ENV = 34
GEN_HOLD_VOL_ENV = 35
GEN_DECAY_VOL_ENV = 36
GEN_SUSTAIN_VOL_ENV = 37
GEN_RELEASE_VOL_ENV = 38
GEN_INSTRUMENT = 41
GEN_KEY_RANGE = 43
GEN_VEL_RANGE = 44
GEN_STARTLOOP_ADDRS_COARSE_OFFSET = 45
GEN_KEYNUM = 46
GEN_VELOCITY = 47
GEN_INITIAL_ATTENUATION = 48
GEN_ENDLOOP_ADDRS_COARSE_OFFSET = 50
GEN_COARSE_TUNE = 51
GEN_FINE_TUNE = 52
GEN_SAMPLE_ID = 53
GEN_SAMPLE_MODES = 54
GEN_SCALE_TUNING = 56
GEN_EXCLUSIVE_CLASS = 57
GEN_OVERRIDING_ROOT_KEY = 58

AMOUNT_MASK = 0xFFFF
SIGN_BIT = 0x8000
BYTE_BITS = 8
BYTE_MASK = 0xFF


class _Name(Kind):
    """Store a 20-byte ASCII name. Truncate longer names and replace non-ASCII characters."""

    @property
    def format(self) -> str:
        return f"{NAME_SIZE}s"

    def decode(self, context: ReadContext, values: tuple[Any, ...], offset: int) -> Any:
        return riff.text(values[0])

    def encode(self, context: WriteContext, value: Any, offset: int) -> tuple[Any, ...]:
        name = value.encode("ascii", "replace")[:NAME_SIZE]
        return (name.ljust(NAME_SIZE, b"\0"),)


Name = Annotated[str, _Name()]


class _Version(Struct, packed=True, size=4):
    major: u16 = VERSION[0]
    minor: u16 = VERSION[1]


class _PresetHeader(Struct, packed=True, size=38):
    preset_name: Name = ""
    preset: u16 = 0
    bank: u16 = 0

    preset_bag_ndx: u16 = 0
    library: u32 = 0
    genre: u32 = 0
    morphology: u32 = 0


class _InstrumentHeader(Struct, packed=True, size=22):
    inst_name: Name = ""

    inst_bag_ndx: u16 = 0


class _Bag(Struct, packed=True, size=4):
    gen_ndx: u16 = 0
    mod_ndx: u16 = 0


class _Generator(Struct, packed=True, size=4):
    gen_oper: u16 = 0
    gen_amount: u16 = 0


class Modulator(Struct, packed=True, size=10):
    """Apply a signed modulation amount to a generator destination."""

    mod_src_oper: u16 = 0
    mod_dest_oper: u16 = 0
    mod_amount: s16 = 0
    mod_amt_src_oper: u16 = 0
    mod_trans_oper: u16 = 0


class Sample(Struct, packed=True, size=46):
    """Describe a sample range within the shared PCM array.

    Offsets count samples and end positions are exclusive. pitch_correction uses cents.
    sample_link selects the matching channel of a stereo sample.
    """

    sample_name: Name = ""

    start: u32 = 0
    end: u32 = 0
    startloop: u32 = 0
    endloop: u32 = 0
    sample_rate: u32 = 0

    original_pitch: u8 = 60
    pitch_correction: s8 = 0

    sample_link: u16 = 0
    sample_type: u16 = SAMPLE_MONO


@dataclass(slots=True)
class Zone:
    generators: list[tuple[int, int]] = field(default_factory=list)
    modulators: list[Modulator] = field(default_factory=list)

    def get(self, generator: int) -> int | None:
        """Find the first generator with this kind. Return None when absent."""
        for number, amount in self.generators:
            if number == generator:
                return amount

        return None


@dataclass(slots=True)
class Preset:
    name: str
    preset: int
    bank: int
    zones: list[Zone] = field(default_factory=list)


@dataclass(slots=True)
class Instrument:
    name: str
    zones: list[Zone] = field(default_factory=list)


@dataclass(slots=True)
class SoundFont:
    name: str = DEFAULT_NAME
    presets: list[Preset] = field(default_factory=list)
    instruments: list[Instrument] = field(default_factory=list)
    samples: list[Sample] = field(default_factory=list)

    data: SampleArray = field(default_factory=lambda: array("h"))
    sound_engine: str = "EMU8000"
    software: str | None = None
    comment: str | None = None


def amount(number: int) -> int:
    """Store a signed 16-bit value in the unsigned generator representation."""
    if not -SIGN_BIT <= number < SIGN_BIT:
        raise ValueError(f"generator amount must be -32768..32767, got {number!r}")

    return number & AMOUNT_MASK


def signed(amount: int) -> int:
    """Interpret an unsigned generator amount as signed 16-bit data."""
    return amount - (AMOUNT_MASK + 1) if amount & SIGN_BIT else amount


def value_range(amount: int) -> range:
    """Expand the stored inclusive key or velocity bounds."""
    return range(amount & BYTE_MASK, (amount >> BYTE_BITS) + 1)


def range_amount(values: range) -> int:
    """Pack a contiguous key or velocity interval into a generator amount."""
    return values.start | (values.stop - 1) << BYTE_BITS


Tables = dict[bytes, memoryview]
Record = TypeVar("Record", bound=Struct)


def read_sf2(data: Buffer) -> SoundFont:
    """Parse uncompressed SoundFont 2 sample data and preset tables."""
    if riff.form_type(data) != b"sfbk":
        raise FormatError(
            f"expected RIFF form b'sfbk', got {riff.form_type(data)!r}",
            offset=0,
            code="bad-magic",
            where="the file header",
        )

    lists = dict(riff.list_chunks(contents) for chunk_id, contents in riff.riff_chunks(data) if chunk_id == b"LIST")
    for form in (b"INFO", b"sdta", b"pdta"):
        if form not in lists:
            raise FormatError(f"soundfont has no {form!r} list", code="missing-section")

    info = lists[b"INFO"]
    version = _Version()
    if b"ifil" in info:
        version = _Version.from_bytes(info[b"ifil"], byte_order=ByteOrder.LITTLE)

    if version.major >= COMPRESSED_VERSION:
        raise UnsupportedError(
            f"unsupported SoundFont version {version.major}.{version.minor}, expected version 2", code="unknown-version"
        )

    name = riff.text(info[b"INAM"]) if b"INAM" in info else DEFAULT_NAME
    comment = riff.text(info[b"ICMT"]) if b"ICMT" in info else None
    samples_data = lists[b"sdta"].get(b"smpl", memoryview(b""))
    sample_data = pcm.decode_pcm16(samples_data, ByteOrder.LITTLE)

    tables = lists[b"pdta"]
    preset_headers = _records(tables, b"phdr", _PresetHeader)
    first_bags = [header.preset_bag_ndx for header in preset_headers]
    preset_zones = _zones(tables, b"p", first_bags)
    presets = [
        Preset(header.preset_name, header.preset, header.bank, zones)
        for header, zones in zip(preset_headers[:-1], preset_zones, strict=True)
    ]

    instrument_headers = _records(tables, b"inst", _InstrumentHeader)
    first_bags = [header.inst_bag_ndx for header in instrument_headers]
    instrument_zones = _zones(tables, b"i", first_bags)
    instruments = [
        Instrument(header.inst_name, zones)
        for header, zones in zip(instrument_headers[:-1], instrument_zones, strict=True)
    ]

    samples = _records(tables, b"shdr", Sample)[:-1]
    sound_engine = riff.text(info[b"isng"]) if b"isng" in info else "EMU8000"
    software = riff.text(info[b"ISFT"]) if b"ISFT" in info else None
    return SoundFont(name, presets, instruments, samples, sample_data, sound_engine, software, comment)


def _records(tables: Tables, chunk_id: bytes, record: type[Record]) -> list[Record]:
    """Read fixed-size table entries together with the required terminal record."""
    table = tables.get(chunk_id)
    size = size_of(record)
    if table is None:
        raise FormatError(f"soundfont has no {chunk_id!r} table", code="missing-section")
    if not table or len(table) % size:
        raise FormatError(
            f"soundfont table {chunk_id!r} has {len(table)} bytes, expected a positive multiple of {size}",
            code="bad-layout",
        )

    reader = BinaryReader(table, ByteOrder.LITTLE)
    return [record.read(reader, offset) for offset in range(0, len(table), size)]


def _zones(tables: Tables, prefix: bytes, first_bags: list[int]) -> list[list[Zone]]:
    bags = _records(tables, prefix + b"bag", _Bag)
    generator_records = _records(tables, prefix + b"gen", _Generator)
    generators = [(record.gen_oper, record.gen_amount) for record in generator_records]
    modulators = _records(tables, prefix + b"mod", Modulator)

    items = []
    for first, following in pairwise(first_bags):
        if not 0 <= first <= following < len(bags):
            raise FormatError(
                f"soundfont {prefix!r} bag range {first}..{following} exceeds {len(bags)} records", code="bad-reference"
            )

        zones = []
        for bag, end in pairwise(bags[first : following + 1]):
            if not bag.gen_ndx <= end.gen_ndx < len(generators):
                raise FormatError(
                    f"soundfont generator range {bag.gen_ndx}..{end.gen_ndx} exceeds {len(generators)} records",
                    code="bad-reference",
                )
            if not bag.mod_ndx <= end.mod_ndx < len(modulators):
                raise FormatError(
                    f"soundfont modulator range {bag.mod_ndx}..{end.mod_ndx} exceeds {len(modulators)} records",
                    code="bad-reference",
                )

            zone_generators = generators[bag.gen_ndx : end.gen_ndx]
            zones.append(Zone(zone_generators, modulators[bag.mod_ndx : end.mod_ndx]))

        items.append(zones)

    return items


def write_sf2(soundfont: SoundFont) -> bytes:
    """Serialize SoundFont 2 tables and append their required terminal entries."""
    writer = BinaryWriter(ByteOrder.LITTLE)
    with riff.write_list(writer, b"RIFF", b"sfbk"):
        with riff.write_list(writer, b"LIST", b"INFO"):
            version = _Version().to_bytes(byte_order=ByteOrder.LITTLE)
            riff.write_chunk(writer, b"ifil", version)
            riff.write_chunk(writer, b"isng", riff.zstr(soundfont.sound_engine))
            riff.write_chunk(writer, b"INAM", riff.zstr(soundfont.name))
            if soundfont.comment is not None:
                riff.write_chunk(writer, b"ICMT", riff.zstr(soundfont.comment))

            if soundfont.software is not None:
                riff.write_chunk(writer, b"ISFT", riff.zstr(soundfont.software))

        with riff.write_list(writer, b"LIST", b"sdta"):
            samples = pcm.encode_pcm16(soundfont.data, ByteOrder.LITTLE)
            riff.write_chunk(writer, b"smpl", samples)

        with riff.write_list(writer, b"LIST", b"pdta"):
            _write_presets(writer, soundfont.presets)
            _write_instruments(writer, soundfont.instruments)
            terminal = Sample("EOS", original_pitch=0, sample_type=0)
            _write_table(writer, b"shdr", [*soundfont.samples, terminal])

    return writer.getvalue()


def _write_presets(writer: BinaryWriter, presets: list[Preset]) -> None:
    headers = []
    bag = 0
    for preset in presets:
        headers.append(_PresetHeader(preset.name, preset.preset, preset.bank, bag))
        bag += len(preset.zones)

    headers.append(_PresetHeader("EOP", preset_bag_ndx=bag))
    _write_table(writer, b"phdr", headers)
    _write_zones(writer, b"p", [zone for preset in presets for zone in preset.zones])


def _write_instruments(writer: BinaryWriter, instruments: list[Instrument]) -> None:
    headers = []
    bag = 0
    for instrument in instruments:
        headers.append(_InstrumentHeader(instrument.name, bag))
        bag += len(instrument.zones)

    headers.append(_InstrumentHeader("EOI", bag))
    _write_table(writer, b"inst", headers)
    zones = [zone for instrument in instruments for zone in instrument.zones]
    _write_zones(writer, b"i", zones)


def _write_zones(writer: BinaryWriter, prefix: bytes, zones: list[Zone]) -> None:
    bags: list[_Bag] = []
    generators: list[_Generator] = []
    modulators: list[Modulator] = []
    for zone in zones:
        bags.append(_Bag(len(generators), len(modulators)))
        generators += [_Generator(number, value) for number, value in zone.generators]
        modulators += zone.modulators

    bags.append(_Bag(len(generators), len(modulators)))
    _write_table(writer, prefix + b"bag", bags)
    _write_table(writer, prefix + b"mod", [*modulators, Modulator()])
    _write_table(writer, prefix + b"gen", [*generators, _Generator()])


def _write_table(writer: BinaryWriter, chunk_id: bytes, records: Sequence[Struct]) -> None:
    table = BinaryWriter(ByteOrder.LITTLE)
    for record in records:
        record.write(table)

    riff.write_chunk(writer, chunk_id, table.getvalue())
