"""Read and write Nintendo DS instrument banks.

read() preserves program numbers and the key or velocity regions of each instrument. write() encodes their record
types and offsets. Wave references identify samples in companion SWAR archives.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Annotated, Any, NamedTuple

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer
from pysar_core.binary.structs import (
    Count,
    ImpliedCount,
    Kind,
    Padding,
    RangeEnd,
    ReadContext,
    Reserved,
    Struct,
    WriteContext,
    offset_of,
    size_of,
    u8,
    u16,
    u32,
)
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats.nitro.common import BLOCK_ALIGNMENT, FileHeader, read_blocks, write_block, write_file_header
from pysar_core.platform import ByteOrder
from pysar_core.versions import Version, VersionRange

MAGIC = "SBNK"
VERSIONS = VersionRange(Version(1, 0), Version(1, 0))

BLOCK_MAGICS = ("DATA",)

INST_INVALID = 0
INST_PCM = 1
INST_PSG = 2
INST_NOISE = 3
INST_DIRECT_PCM = 4
INST_NULL = 5
INST_DRUM_SET = 16
INST_KEY_SPLIT = 17

SINGLE_TYPES = frozenset({INST_PCM, INST_PSG, INST_NOISE, INST_DIRECT_PCM, INST_NULL})

WAVE_ARC_SLOTS = 4
WAVE_ARC_LINK_SIZE = 0x20

KEY_SPLIT_RANGES = 8

HIGHEST_KEY = 127

RELEASE_IGNORING_LENGTH = 0xFF
RELEASE_AFTER_IGNORING = 0

INST_TYPE_BITS = 8
INST_TYPE_MASK = 0xFF
MAX_INST_OFFSET = 0xFFFFFF
INST_OFFSET_SIZE = 4


class SNDInstParam(Struct, size=0x0A):
    wave: Annotated[tuple[u16, ...], 2] = (0, 0)
    original_key: u8 = 60
    attack: u8 = 127
    decay: u8 = 127
    sustain: u8 = 127
    release: u8 = 127
    pan: u8 = 64

    @property
    def wave_index(self) -> int:
        return self.wave[0]

    @wave_index.setter
    def wave_index(self, index: int) -> None:
        self.wave = (index, self.wave[1])

    @property
    def wave_arc_index(self) -> int:
        return self.wave[1]


class SNDInstData(Struct, size=0x0C):
    type: u8 = INST_PCM
    padding = Padding(1)
    param: SNDInstParam = field(default_factory=SNDInstParam)


class SNDDrumSet(Struct):
    min: u8 = 0
    last = RangeEnd(u8, "min", "inst_offset")
    inst_offset: list[SNDInstData] = field(default_factory=list)

    @property
    def max(self) -> int:
        return self.min + len(self.inst_offset) - 1


class _KeySplitCount(ImpliedCount):
    def decode(self, context: ReadContext, values: tuple[()], offset: int) -> int:
        keys: tuple[int, ...] = context.field("key")
        count = _used_ranges(keys)
        if any(keys[count:]):
            raise FormatError(
                "a key split has ranges after an unused one", offset=context.struct_start + count, code="bad-value"
            )

        return count

    def encode(self, context: WriteContext, value: None, offset: int) -> tuple[()]:
        keys: tuple[int, ...] = context.field("key")
        instruments: list[SNDInstData] = context.field("inst_offset")
        if len(instruments) != _used_ranges(keys) or any(keys[len(instruments) :]):
            raise WriteError(f"key split {keys!r} needs one instrument per leading nonzero key, got {len(instruments)}")

        return ()


class SNDKeySplit(Struct):
    key: Annotated[tuple[u8, ...], KEY_SPLIT_RANGES] = (0,) * KEY_SPLIT_RANGES
    count = _KeySplitCount("inst_offset")
    inst_offset: list[SNDInstData] = field(default_factory=list)


class InstOffset(NamedTuple):
    type: int
    offset: int


class _InstOffsetKind(Kind):
    @property
    def alignment(self) -> int:
        return INST_OFFSET_SIZE

    @property
    def format(self) -> str:
        return "I"

    def decode(self, context: ReadContext, values: tuple[Any, ...], offset: int) -> Any:
        (value,) = values
        return InstOffset(value & INST_TYPE_MASK, value >> INST_TYPE_BITS)

    def encode(self, context: WriteContext, value: Any, offset: int) -> tuple[Any, ...]:
        entry: InstOffset = value
        if not 0 <= entry.offset <= MAX_INST_OFFSET:
            raise WriteError(f"instruments can't be stored at 0x{entry.offset:X}, only up to 0x{MAX_INST_OFFSET:X}")

        return (entry.offset << INST_TYPE_BITS | entry.type,)


class SNDBankData(Struct):
    wave_arc_link = Reserved(WAVE_ARC_LINK_SIZE)
    inst_count = Count(u32, "inst_offset")
    inst_offset: list[Annotated[InstOffset, _InstOffsetKind()]] = field(default_factory=list)


Instrument = SNDInstData | SNDDrumSet | SNDKeySplit


@dataclass(slots=True)
class Layout:
    order: list[int | bytes] = field(default_factory=list)
    shared: dict[int, int] = field(default_factory=dict)


@dataclass(slots=True)
class Sbnk:
    instruments: list[Instrument | None] = field(default_factory=list)
    version: Version = VERSIONS.newest
    layout: Layout = field(default_factory=Layout)
    unplayed_waves: list[tuple[int, int]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class KeyRegion:
    low: int
    high: int
    instrument: SNDInstData


def key_regions(instrument: Instrument) -> list[KeyRegion]:
    """Return the keys each part of an instrument plays.

    Bounds past the highest key are cut there. Some games end key splits at 128, like Bowser's Inside Story.
    """
    if isinstance(instrument, SNDInstData):
        return [KeyRegion(0, HIGHEST_KEY, instrument)]

    if isinstance(instrument, SNDDrumSet):
        keys = enumerate(instrument.inst_offset, start=instrument.min)
        return [KeyRegion(key, key, data) for key, data in keys if key <= HIGHEST_KEY]

    regions = []
    low = 0
    for high, data in zip(instrument.key, instrument.inst_offset, strict=False):
        if low <= min(high, HIGHEST_KEY):
            regions.append(KeyRegion(low, min(high, HIGHEST_KEY), data))

        low = max(low, high + 1)

    return regions


def _used_ranges(keys: Sequence[int]) -> int:
    return keys.index(0) if 0 in keys else len(keys)


def read(data: Buffer) -> Sbnk:
    reader = BinaryReader(data, ByteOrder.LITTLE)
    header = FileHeader.read(reader, MAGIC, VERSIONS)
    (data_block,) = read_blocks(reader, header, BLOCK_MAGICS)
    entries = SNDBankData.read(reader, data_block.body).inst_offset

    table = data_block.body + offset_of(SNDBankData, "inst_offset")
    instruments = [
        _read_instrument(reader, entry, table + program * INST_OFFSET_SIZE) for program, entry in enumerate(entries)
    ]

    start = table + len(entries) * INST_OFFSET_SIZE
    end = data_block.offset + data_block.size
    layout = _layout_of(reader, entries, instruments, start, end)
    return Sbnk(instruments, header.version, layout)


def _read_instrument(reader: BinaryReader, entry: InstOffset, offset: int) -> Instrument | None:
    if entry.type == INST_INVALID:
        if entry.offset:
            raise UnsupportedError("programs without an instrument that point at data are not supported", offset=offset)

        return None

    if entry.type in SINGLE_TYPES:
        return SNDInstData(entry.type, SNDInstParam.read(reader, entry.offset))

    if entry.type == INST_DRUM_SET:
        return SNDDrumSet.read(reader, entry.offset)

    if entry.type == INST_KEY_SPLIT:
        return SNDKeySplit.read(reader, entry.offset)

    raise FormatError(f"unknown instrument type {entry.type}", offset=offset, code="bad-value")


def _layout_of(
    reader: BinaryReader, entries: list[InstOffset], instruments: list[Instrument | None], start: int, end: int
) -> Layout:
    owners, shared = _owners(entries, instruments)
    order: list[int | bytes] = []
    position = start
    for offset, program in sorted(owners.items()):
        if offset < position:
            raise UnsupportedError("instruments whose data overlaps are not supported", offset=offset)

        if offset > position:
            order.append(reader.bytes_at(position, offset - position))

        order.append(program)
        position = offset + _data_size(_stored(instruments[program]))

    if position > end:
        raise FormatError(
            "an instrument's data runs past the DATA block", offset=position, code="bad-offset", where="the DATA block"
        )

    rest = reader.bytes_at(position, end - position)
    zeros = len(rest) - len(rest.rstrip(b"\0"))
    unused = rest[: len(rest) - min(zeros, BLOCK_ALIGNMENT - 1)]
    if unused:
        order.append(unused)

    if order == _default_order(instruments, shared):
        order = []

    return Layout(order, shared)


def _owners(entries: list[InstOffset], instruments: list[Instrument | None]) -> tuple[dict[int, int], dict[int, int]]:
    owners: dict[int, int] = {}
    shared: dict[int, int] = {}
    pairs = zip(entries, instruments, strict=True)
    for program, (entry, instrument) in enumerate(pairs):
        if instrument is None:
            continue

        owner = owners.setdefault(entry.offset, program)
        if owner == program:
            continue

        if instruments[owner] != instrument:
            raise UnsupportedError(
                "instruments of different types that share their data are not supported", offset=entry.offset
            )

        shared[program] = owner

    return owners, shared


def write(sbnk: Sbnk) -> bytes:
    instruments = sbnk.instruments
    shared = _shared(instruments, sbnk.layout)
    stored = _stored_order(instruments, shared, sbnk.layout)

    writer = BinaryWriter(ByteOrder.LITTLE)
    block_count = len(BLOCK_MAGICS)
    file_size = write_file_header(writer, MAGIC, sbnk.version, VERSIONS, block_count)

    with write_block(writer, "DATA", BLOCK_ALIGNMENT) as data_block:
        table = data_block.body + offset_of(SNDBankData, "inst_offset")
        position = table + len(instruments) * INST_OFFSET_SIZE
        offsets: dict[int, int] = {}
        for item in stored:
            if isinstance(item, int):
                offsets[item] = position
                position += _data_size(_stored(instruments[item]))
            else:
                position += len(item)

        offsets.update((program, offsets[owner]) for program, owner in shared.items())
        entries = [_entry(instrument, offsets.get(program, 0)) for program, instrument in enumerate(instruments)]
        SNDBankData(entries).write(writer)

        for item in stored:
            if isinstance(item, int):
                _stored(instruments[item]).write(writer)
            else:
                writer.write(item)

    writer.fill(file_size, writer.pos)
    return writer.getvalue()


def _shared(instruments: list[Instrument | None], layout: Layout) -> dict[int, int]:
    count = len(instruments)
    return {
        program: owner
        for program, owner in layout.shared.items()
        if program < count
        and owner < count
        and owner not in layout.shared
        and instruments[program] is not None
        and instruments[program] == instruments[owner]
    }


def _stored_order(instruments: list[Instrument | None], shared: dict[int, int], layout: Layout) -> list[int | bytes]:
    default = _default_order(instruments, shared)
    if not layout.order:
        return default

    left = set(default)
    stored: list[int | bytes] = []
    for item in layout.order:
        if isinstance(item, bytes):
            stored.append(item)
        elif item in left:
            stored.append(item)
            left.remove(item)

    stored.extend(program for program in default if program in left)
    return stored


def _default_order(instruments: list[Instrument | None], shared: dict[int, int]) -> list[int | bytes]:
    kinds = (SNDInstData, SNDDrumSet, SNDKeySplit)
    order: list[int | bytes] = []
    for kind in kinds:
        order.extend(
            program
            for program, instrument in enumerate(instruments)
            if isinstance(instrument, kind) and program not in shared
        )

    return order


def _entry(instrument: Instrument | None, offset: int) -> InstOffset:
    if instrument is None:
        return InstOffset(INST_INVALID, 0)

    if isinstance(instrument, SNDDrumSet):
        return InstOffset(INST_DRUM_SET, offset)

    if isinstance(instrument, SNDKeySplit):
        return InstOffset(INST_KEY_SPLIT, offset)

    if instrument.type not in SINGLE_TYPES:
        raise WriteError(f"a program can't play an SNDInstData of type {instrument.type}")

    return InstOffset(instrument.type, offset)


def _stored(instrument: Instrument | None) -> SNDInstParam | SNDDrumSet | SNDKeySplit:
    if instrument is None:
        raise TypeError("programs without an instrument store no data")

    if isinstance(instrument, SNDInstData):
        return instrument.param

    return instrument


def _data_size(data: SNDInstParam | SNDDrumSet | SNDKeySplit) -> int:
    if isinstance(data, SNDInstParam):
        return size_of(SNDInstParam)

    regions = len(data.inst_offset)
    return offset_of(type(data), "inst_offset") + regions * size_of(SNDInstData)
