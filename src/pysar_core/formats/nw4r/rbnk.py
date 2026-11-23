"""Read and write Wii instrument banks across beta and retail layouts.

read() loads program regions and available embedded wave metadata. write() selects records by bank version.
Banks from version 1.2 onward use a separate wave archive.
"""

from dataclasses import dataclass, field
from typing import Annotated, Any, ClassVar

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer
from pysar_core.binary.structs import (
    Count,
    ImpliedCount,
    Kind,
    Number,
    Padding,
    RangeEnd,
    ReadContext,
    Reserved,
    Struct,
    StructKind,
    Wrapper,
    WriteContext,
    check_unstored,
    converted,
    f32,
    offset_of,
    s32,
    size_of,
    u8,
    u16,
)
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats.nw4r import beta
from pysar_core.formats.nw4r.fields import (
    REF_ALIGNMENT,
    TYPED_OFFSET_FORMAT,
    WORD_SIZE,
    NullRef,
    OptionalTypedOffset,
    Ref,
    Table,
    fill_data_ref,
    fill_typed_offset,
)
from pysar_core.formats.nw4r.file_layout import (
    FILE_HEADER_SIZE,
    HAS_SECTION_TABLE,
    HEADER_SIZE_OFFSET,
    SEQUENTIAL_BLOCK_ALIGNMENT,
    BlockLocation,
    FileHeader,
    fill_block_directory,
    read_blocks,
    reserve_block_directory,
    write_block,
    write_file_header,
    write_header_without_directory,
)
from pysar_core.formats.nw4r.references import REF_FORMAT, DataRef
from pysar_core.formats.nw4r.rwav import EmbeddedWaveInfo, WaveInfo
from pysar_core.versions import Feature, Version, VersionRange

MAGIC = "RBNK"
VERSIONS = VersionRange(Version(0, 1), Version(1, 2))

# Version 0.2 extends the version 0.1 instrument record by two bytes.
INST_PARAM_TAIL = Feature("two more bytes in InstParams", since=Version(0, 2))

# Version 1.1 banks are treated as having a reserved word after each wave and channel record.
WAVE_INFO_RESERVED = Feature("reserved words in WaveInfos", since=Version(1, 0))

# Before version 1.1 playback ignores instrument tuning and uses volume 127.
INSTRUMENT_VOLUMES = Feature("instrument volumes and tunes", since=Version(1, 1))

# Version 1.2 moves samples into a separate wave archive and removes WAVE.
WAVE_ARCHIVES = Feature("waves in a wave archive", since=Version(1, 2))

HEADER_SIZE = 0x20
BLOCK_ALIGNMENT = 0x20

BLOCK_MAGICS = ("DATA", "WAVE")

REGION_INVALID = 0
REGION_DIRECT = 1
REGION_RANGE_TABLE = 2
REGION_INDEX_TABLE = 3
REGION_NULL = 4


BETA_REGION_DIRECT = 0x01
BETA_REGION_INDEX_TABLE = 0x10
BETA_REGION_RANGE_TABLE = 0x11

BETA_RANGE_KEYS = 8
HIGHEST_KEY = 127

# Beta layouts omit these settings. Use the corresponding playback defaults.
_RETAIL_INSTRUMENT_FIELDS = {
    name: Feature(description, since=Version(1, 0))
    for name, description in (
        ("hold", "envelope holds"),
        ("wave_data_location_type", "wave data location types"),
        ("note_off_type", "note off types"),
        ("alternate_assign", "alternate assignments"),
        ("volume", "instrument volumes"),
        ("tune", "instrument tunes"),
    )
}

WAVE_DATA_LOCATION_INDEX = 0
NOTE_OFF_TYPE_RELEASE = 0
NOTE_OFF_TYPE_IGNORE = 1


class _StructOffset(Kind):
    @property
    def format(self) -> str:
        return ""

    @property
    def value_count(self) -> int:
        return 0

    def decode(self, context: ReadContext, values: tuple[Any, ...], offset: int) -> Any:
        return context.struct_start

    def encode(self, context: WriteContext, value: Any, offset: int) -> tuple[Any, ...]:
        return ()


class _InstRefKind(Kind):
    def __init__(self, *, in_table: bool) -> None:
        self.in_table = in_table

    @property
    def alignment(self) -> int:
        return WORD_SIZE

    @property
    def format(self) -> str:
        return REF_FORMAT

    @property
    def value_count(self) -> int:
        return 3

    def decode(self, context: ReadContext, values: tuple[Any, ...], offset: int) -> Any:
        ref = DataRef(*values)
        if ref.data_type in (REGION_INVALID, REGION_NULL):
            return None

        region = REGIONS.get(ref.data_type)
        if region is None:
            raise FormatError(f"unknown region type {ref.data_type}", offset=offset, code="bad-value")

        target = ref.resolve(context.required_base, source_offset=offset)
        if target is None:
            raise FormatError(f"a region of type {ref.data_type} is null", offset=offset, code="bad-offset")

        return context.read(StructKind(region), target)

    def encode(self, context: WriteContext, value: Any, offset: int) -> tuple[Any, ...]:
        if value is None and not self.in_table:
            return 0, 0, 0

        kind: Kind
        if value is None:
            kind = _StructOffset()
            data_type, alignment = REGION_NULL, kind.alignment
        elif type(value) in REGIONS.values():
            kind = StructKind(type(value))
            data_type, alignment = value.DATA_TYPE, REF_ALIGNMENT
        else:
            raise WriteError(f"not a region: {value!r}")

        base = context.required_base

        def point_at(target: int) -> None:
            fill_data_ref(context.writer, offset, data_type, target - base)

        context.write_later(kind, value, point_at, alignment)
        return 0, 0, 0


class _InstRefWrapper(Wrapper):
    def __init__(self, *, in_table: bool) -> None:
        self.in_table = in_table

    def wrap(self, inner: Any) -> Kind:
        return _InstRefKind(in_table=self.in_table)


InstRef = Annotated["Region | None", _InstRefWrapper(in_table=True)]
ProgramRef = Annotated["Region | None", _InstRefWrapper(in_table=False)]


class InstParam(Struct, size=0x30):
    DATA_TYPE: ClassVar[int] = REGION_DIRECT

    # Wave index in the companion archive or the embedded WAVE block before version 1.2.
    wave_index: s32 = 0
    attack: u8 = 127
    decay: u8 = 127
    sustain: u8 = 127
    release: u8 = 127
    hold: u8 = 0
    wave_data_location_type: u8 = WAVE_DATA_LOCATION_INDEX
    note_off_type: u8 = NOTE_OFF_TYPE_RELEASE
    alternate_assign: u8 = 0
    # MIDI key that plays the sample at its original pitch.
    original_key: u8 = 60
    volume: u8 = 127
    pan: u8 = 64
    padding = Padding(1)
    # Playback-rate multiplier.
    tune: f32 = 1.0
    lfo_table = NullRef("LFO")
    envelope_table = NullRef("Envelope")
    randomizer_table = NullRef("Randomizer")
    padding = Padding(4)


class RangeTable(Struct):
    DATA_TYPE: ClassVar[int] = REGION_RANGE_TABLE

    count = Count(u8, "keys", "regions")
    keys: list[u8] = field(default_factory=list)
    regions: list[InstRef] = field(default_factory=list)


class IndexTable(Struct):
    DATA_TYPE: ClassVar[int] = REGION_INDEX_TABLE

    min: u8 = 0
    last = RangeEnd(u8, "min", "regions")
    padding = Padding(2)
    regions: list[InstRef] = field(default_factory=list)

    @property
    def max(self) -> int:
        return self.min + len(self.regions) - 1


Region = InstParam | RangeTable | IndexTable
REGIONS: dict[int, type[Region]] = {region.DATA_TYPE: region for region in (InstParam, RangeTable, IndexTable)}


class _DataBlock(Struct):
    instruments: Table[ProgramRef] = field(default_factory=list)


_WaveInfo = Annotated[WaveInfo, EmbeddedWaveInfo(beta.WAVE_CHANNELS, WAVE_INFO_RESERVED)]


class _WaveBlock(Struct):
    waves: Table[Ref[_WaveInfo]] = field(default_factory=list)


class _BetaInstParam(Struct, size=0x0C):
    DATA_TYPE: ClassVar[int] = BETA_REGION_DIRECT

    wave_index: u16 = 0
    padding = Reserved(2)
    original_key: u8 = 60
    attack: u8 = 127
    decay: u8 = 127
    sustain: u8 = 127
    release: u8 = 127
    pan: u8 = 64
    padding = Reserved(2, when_feature_present=INST_PARAM_TAIL)


class _BetaTableRegionType(Number):
    is_field = False

    def __init__(self) -> None:
        super().__init__("B")

    def decode(self, context: ReadContext, values: tuple[int, ...], offset: int) -> int:
        (region_type,) = values
        if region_type != BETA_REGION_DIRECT:
            raise UnsupportedError(f"regions of type 0x{region_type:02X} in tables are not supported", offset=offset)

        return region_type

    def encode(self, context: WriteContext, value: None, offset: int) -> tuple[int]:
        return (BETA_REGION_DIRECT,)


class _BetaTableRegion(Struct):
    region_type = _BetaTableRegionType()
    padding = Padding(1)
    param: _BetaInstParam = field(default_factory=_BetaInstParam)


class _BetaRangeCount(ImpliedCount):
    def decode(self, context: ReadContext, values: tuple[()], offset: int) -> int:
        keys: list[int] = context.field("keys")
        start = context.struct_start + offset_of(_BetaRangeTable, "keys")
        if HIGHEST_KEY not in keys:
            raise FormatError(f"a range table doesn't reach key {HIGHEST_KEY}", offset=start, code="bad-value")

        count = keys.index(HIGHEST_KEY) + 1
        if any(keys[count:]):
            raise FormatError(f"a range table has keys after key {HIGHEST_KEY}", offset=start + count, code="bad-value")

        return count


class _BetaRangeTable(Struct):
    DATA_TYPE: ClassVar[int] = BETA_REGION_RANGE_TABLE

    keys: Annotated[tuple[u8, ...], BETA_RANGE_KEYS] = (0,) * BETA_RANGE_KEYS
    count = _BetaRangeCount("regions")
    regions: list[_BetaTableRegion] = field(default_factory=list)
    stored_at: Annotated[int, _StructOffset()] = 0


class _BetaIndexTable(Struct):
    DATA_TYPE: ClassVar[int] = BETA_REGION_INDEX_TABLE

    min: u8 = 0
    last = RangeEnd(u8, "min", "regions")
    regions: list[_BetaTableRegion] = field(default_factory=list)
    stored_at: Annotated[int, _StructOffset()] = 0


_BetaRegion = _BetaInstParam | _BetaRangeTable | _BetaIndexTable


class _BetaDataBlock(Struct):
    padding = Reserved(beta.DATA_RESERVED_SIZE)
    instruments: Table[OptionalTypedOffset[_BetaRegion]] = field(default_factory=list)


@dataclass(slots=True)
class BetaBankLayout:
    table_program_order: list[int] = field(default_factory=list)


@dataclass(slots=True)
class Rbnk:
    # Program numbers are list indexes. Missing programs use None.
    instruments: list[Region | None] = field(default_factory=list)
    # None from version 1.2 onward because sample metadata lives in the companion archive.
    waves: list[WaveInfo] | None = None
    version: Version = VERSIONS.newest
    layout: BetaBankLayout = field(default_factory=BetaBankLayout)


def read(data: Buffer) -> Rbnk:
    reader = BinaryReader(data)
    header = FileHeader.read(reader, MAGIC, VERSIONS)
    version = header.version
    blocks = read_blocks(reader, header, _block_magics(version))
    if not HAS_SECTION_TABLE.available_in(version):
        return _read_beta(reader, blocks, version)

    if WAVE_ARCHIVES.available_in(version):
        if header.header_size < HEADER_SIZE:
            raise FormatError(
                "the RBNK header needs room for DATA and WAVE section entries",
                offset=HEADER_SIZE_OFFSET,
                code="bad-layout",
                where="the file header",
            )

        wave_entry_offset = FILE_HEADER_SIZE + size_of(BlockLocation)
        wave_location = BlockLocation.read(reader, wave_entry_offset)
        if wave_location.offset or wave_location.size:
            raise FormatError(
                "an absent WAVE section must have a zero offset and size",
                offset=wave_entry_offset,
                code="bad-value",
                where="the file header",
            )

    data_block = blocks[0]
    body = data_block.body
    data_reader = BinaryReader(reader.view_at(0, data_block.offset + data_block.size))
    instruments = _DataBlock.read(data_reader, body, base=body).instruments

    waves = None
    if not WAVE_ARCHIVES.available_in(version):
        wave_block = blocks[1]
        body = wave_block.body
        wave_reader = BinaryReader(reader.view_at(0, wave_block.offset + wave_block.size))
        waves = _WaveBlock.read(wave_reader, body, base=body, version=version).waves

    return Rbnk(instruments, waves, version)


def _read_beta(reader: BinaryReader, blocks: list[BlockLocation], version: Version) -> Rbnk:
    data_block, wave_block = blocks
    data_reader = BinaryReader(reader.view_at(0, data_block.offset + data_block.size))
    body = _BetaDataBlock.read(data_reader, data_block.body, base=0, version=version)
    stored = body.instruments

    instruments = [None if region is None else _from_beta_region(region) for region in stored]

    waves = beta.read_wave_block(reader, wave_block, version)
    return Rbnk(instruments, waves, version, _beta_layout(stored))


def _from_beta_region(stored: _BetaRegion) -> Region:
    if isinstance(stored, _BetaInstParam):
        return converted(stored, InstParam)

    regions: list[Region | None] = [converted(region.param, InstParam) for region in stored.regions]

    if isinstance(stored, _BetaRangeTable):
        return RangeTable(list(stored.keys[: len(regions)]), regions)

    return IndexTable(stored.min, regions)


def _beta_layout(regions: list[_BetaRegion | None]) -> BetaBankLayout:
    tables = [
        (region.stored_at, program)
        for program, region in enumerate(regions)
        if isinstance(region, _BetaRangeTable | _BetaIndexTable)
    ]

    stored_order = [program for _, program in sorted(tables)]
    program_order = [program for _, program in tables]

    if stored_order == program_order:
        return BetaBankLayout()

    return BetaBankLayout(table_program_order=stored_order)


def write(rbnk: Rbnk) -> bytes:
    version = rbnk.version
    has_wave_block = not WAVE_ARCHIVES.available_in(version)
    if has_wave_block != (rbnk.waves is not None):
        state = "need" if has_wave_block else "cannot have"
        raise UnsupportedError(f"rbnk version {version} files {state} a WAVE block")

    if not HAS_SECTION_TABLE.available_in(version):
        assert rbnk.waves is not None
        return _write_beta(rbnk, rbnk.waves)

    writer = BinaryWriter()
    block_count = len(_block_magics(version))
    file_size = write_file_header(writer, MAGIC, version, VERSIONS, HEADER_SIZE, block_count)
    block_directory = reserve_block_directory(writer, len(BLOCK_MAGICS))
    writer.align(HEADER_SIZE)

    with write_block(writer, "DATA", BLOCK_ALIGNMENT) as data_block:
        body = _DataBlock(rbnk.instruments)
        body.write(writer, base=data_block.body, version=version)

    wave_block = BlockLocation(0, 0)
    if rbnk.waves is not None:
        with write_block(writer, "WAVE", BLOCK_ALIGNMENT) as wave_block:
            waves = _WaveBlock(rbnk.waves)
            waves.write(writer, base=wave_block.body, version=version)

    fill_block_directory(writer, block_directory, [data_block, wave_block])
    writer.fill(file_size, writer.pos)

    return writer.getvalue()


def _write_beta(rbnk: Rbnk, waves: list[WaveInfo]) -> bytes:
    version = rbnk.version
    writer = BinaryWriter()
    block_count = len(beta.BLOCK_MAGICS)
    file_size = write_header_without_directory(writer, MAGIC, version, VERSIONS, block_count)

    stored = [
        (program, _to_beta_region(region, version))
        for program, region in _regions_in_write_order(rbnk.instruments, rbnk.layout)
    ]
    _write_beta_data_block(writer, len(rbnk.instruments), stored, version)
    beta.write_wave_block(writer, waves, version)

    writer.fill(file_size, writer.pos)
    return writer.getvalue()


def _write_beta_data_block(
    writer: BinaryWriter, program_count: int, ordered_regions: list[tuple[int, _BetaRegion]], version: Version
) -> None:
    with write_block(writer, "DATA", SEQUENTIAL_BLOCK_ALIGNMENT):
        writer.zeros(beta.DATA_RESERVED_SIZE)
        writer.u32(program_count)
        offsets = [writer.reserve(TYPED_OFFSET_FORMAT) for _ in range(program_count)]

        for program, region in ordered_regions:
            fill_typed_offset(writer, offsets[program], region.DATA_TYPE, writer.pos)
            region.write(writer, version=version)


def _block_magics(version: Version) -> tuple[str, ...]:
    if WAVE_ARCHIVES.available_in(version):
        return ("DATA",)

    return BLOCK_MAGICS


def _regions_in_write_order(instruments: list[Region | None], layout: BetaBankLayout) -> list[tuple[int, Region]]:
    found = [(program, region) for program, region in enumerate(instruments) if region is not None]
    params = [pair for pair in found if isinstance(pair[1], InstParam)]
    tables = [pair for pair in found if not isinstance(pair[1], InstParam)]

    first = {program: rank for rank, program in enumerate(layout.table_program_order)}
    tables.sort(key=lambda pair: first.get(pair[0], len(first)))
    return params + tables


def _to_beta_region(region: Region, version: Version) -> _BetaRegion:
    if isinstance(region, InstParam):
        return _to_beta_inst_param(region, version)

    if not isinstance(region, RangeTable | IndexTable):
        raise WriteError(f"not a region: {region!r}")

    regions = [_to_beta_table_region(inner, version) for inner in region.regions]
    if isinstance(region, IndexTable):
        return _BetaIndexTable(region.min, regions)

    keys = list(region.keys)
    if len(keys) != len(regions):
        raise WriteError("keys and regions need the same number of values")

    if len(keys) > BETA_RANGE_KEYS:
        raise WriteError(f"range tables of RBNK version {version} have at most {BETA_RANGE_KEYS} regions")

    # A region reaching the maximum key terminates the table during reading.
    if HIGHEST_KEY not in keys or keys.index(HIGHEST_KEY) != len(keys) - 1:
        raise WriteError(f"in RBNK version {version}, only the last region of a range table ends at key {HIGHEST_KEY}")

    unused = BETA_RANGE_KEYS - len(keys)
    return _BetaRangeTable(tuple(keys) + (0,) * unused, regions)


def _to_beta_table_region(region: Region | None, version: Version) -> _BetaTableRegion:
    if not isinstance(region, InstParam):
        raise WriteError(f"tables of RBNK version {version} can only hold InstParams")

    return _BetaTableRegion(_to_beta_inst_param(region, version))


def _to_beta_inst_param(param: InstParam, version: Version) -> _BetaInstParam:
    for name, feature in _RETAIL_INSTRUMENT_FIELDS.items():
        check_unstored(param, name, feature, version)

    beta.check_wave_index(param.wave_index, MAGIC, version)
    return converted(param, _BetaInstParam)
