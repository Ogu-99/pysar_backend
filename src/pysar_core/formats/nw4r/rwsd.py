from dataclasses import dataclass, field, fields
from typing import Annotated, ClassVar

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer
from pysar_core.binary.structs import (
    Padding,
    Reserved,
    Struct,
    f32,
    s32,
    size_of,
    u8,
    u16,
    u32,
    unstored_error,
)
from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.formats.nw4r import beta
from pysar_core.formats.nw4r.fields import NullRef, Offset, Ref, Table, TypedOffset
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
from pysar_core.formats.nw4r.rwav import EmbeddedWaveInfo, WaveInfo
from pysar_core.versions import Feature, Version, VersionRange

MAGIC = "RWSD"
VERSIONS = VersionRange(Version(0, 1), Version(1, 3))


ENTRY_DETAILS = Feature("details of entries besides their wave", since=Version(1, 0))

# Files of version 1.1 and newer have usable pitch and pan values for entries
# and notes.
# Apparently older version values (so from 1.0) get entirely ignored
# and set to the default value instead.
NOTE_PARAMS = Feature("the pitches and pans of entries", since=Version(1, 1))

# Starting with version 1.1, the WAVE block begins with the number of waves.
WAVE_COUNT = Feature("a count of the waves", since=Version(1, 1))

# WaveInfos and their channels end with a reserved word in version 1.2 files
# but not in 1.0 files.
# I didn't find any 1.1 files, so I assume they have to come with
# the count of the WAVE block.
WAVE_INFO_RESERVED = Feature("reserved words in WaveInfos", since=Version(1, 1))

SENDS = Feature("the sends of entries", since=Version(1, 2))

# From version 1.3 on, the waves are kept in a separate wave archive and the
# file no longer has a WAVE block.
WAVE_ARCHIVES = Feature("waves in a wave archive", since=Version(1, 3))

HEADER_SIZE = 0x20
BLOCK_ALIGNMENT = 0x20

BLOCK_MAGICS = ("DATA", "WAVE")

# The data type of every typed offset to an entry in the beta layout.
BETA_WSD = 0x01


#
# Structs
#


class WsdInfo(Struct, size=0x20):
    pitch: f32 = 1.0
    pan: u8 = 64
    surround_pan: u8 = 0
    fx_send_a: u8 = 0
    fx_send_b: u8 = 0
    fx_send_c: u8 = 0
    main_send: u8 = 127
    envelope_table = NullRef("Envelope")
    randomizer_table = NullRef("Randomizer")
    padding = Padding(4)


class NoteEvent(Struct, size=0x10):
    position: f32 = 0.0
    length: f32 = 0.0
    note_index: u32 = 0
    padding = Padding(4)


class TrackInfo(Struct):
    note_events: Ref[Table[Ref[NoteEvent]]] = field(default_factory=list)


class NoteInfo(Struct, size=0x30):
    wave_index: s32 = 0
    attack: u8 = 127
    decay: u8 = 127
    sustain: u8 = 127
    release: u8 = 127
    hold: u8 = 0
    padding = Padding(3)
    original_key: u8 = 60
    volume: u8 = 127
    pan: u8 = 64
    surround_pan: u8 = 0
    pitch: f32 = 1.0
    lfo_table = NullRef("LFO")
    envelope_table = NullRef("Envelope")
    randomizer_table = NullRef("Randomizer")
    padding = Padding(4)


class Wsd(Struct):
    info: Ref[WsdInfo] = field(default_factory=WsdInfo)
    tracks: Ref[Table[Ref[TrackInfo]]] = field(default_factory=list)
    notes: Ref[Table[Ref[NoteInfo]]] = field(default_factory=list)


class _DataBlock(Struct):
    wsds: Table[Ref[Wsd]] = field(default_factory=list)


_WaveInfo = Annotated[
    WaveInfo, EmbeddedWaveInfo(beta.WAVE_CHANNELS, WAVE_INFO_RESERVED)
]


class _WaveBlock(Struct):
    waves: Table[Offset[_WaveInfo]] = field(default_factory=list)


#
# Structs of the beta layout
#


class _BetaWsd(Struct, size=0x04):
    DATA_TYPE: ClassVar[int] = BETA_WSD

    wave_index: u16 = 0
    padding = Reserved(2)


class _BetaDataBlock(Struct):
    padding = Reserved(beta.DATA_RESERVED_SIZE)
    wsds: Table[TypedOffset[_BetaWsd]] = field(default_factory=list)


#
# Wave sound data
#


@dataclass(slots=True)
class Rwsd:
    wsds: list[Wsd] = field(default_factory=list)
    waves: list[WaveInfo] | None = None
    version: Version = VERSIONS.newest


def single_note_wsd(wave_index: int) -> Wsd:
    return Wsd(tracks=[TrackInfo([NoteEvent()])], notes=[NoteInfo(wave_index)])


#
# Reading
#


def read(data: Buffer) -> Rwsd:
    reader = BinaryReader(data)
    header = FileHeader.read(reader, MAGIC, VERSIONS)
    version = header.version
    blocks = read_blocks(reader, header, _block_magics(version))
    if not HAS_SECTION_TABLE.available_in(version):
        return _read_beta(reader, blocks, version)

    if WAVE_ARCHIVES.available_in(version):
        if header.header_size < HEADER_SIZE:
            raise FormatError(
                "The RWSD header needs room for DATA and WAVE section entries",
                offset=HEADER_SIZE_OFFSET,
            )

        wave_entry_offset = FILE_HEADER_SIZE + size_of(BlockLocation)
        wave_location = BlockLocation.read(reader, wave_entry_offset)
        if wave_location.offset or wave_location.size:
            raise FormatError(
                "An absent WAVE section must have a zero offset and size",
                offset=wave_entry_offset,
            )

    data_block = blocks[0]
    body = data_block.body
    data_reader = BinaryReader(reader.view_at(0, data_block.offset + data_block.size))
    wsds = _DataBlock.read(data_reader, body, base=body).wsds

    waves = None
    if not WAVE_ARCHIVES.available_in(version):
        waves = _read_wave_block(reader, blocks[1], version)

    return Rwsd(wsds, waves, version)


def _read_beta(
    reader: BinaryReader, blocks: list[BlockLocation], version: Version
) -> Rwsd:
    data_block, wave_block = blocks
    data_reader = BinaryReader(reader.view_at(0, data_block.offset + data_block.size))
    body = _BetaDataBlock.read(data_reader, data_block.body, base=0)
    wsds = [single_note_wsd(stored.wave_index) for stored in body.wsds]
    waves = beta.read_wave_block(reader, wave_block, version)
    return Rwsd(wsds, waves, version)


def _read_wave_block(
    reader: BinaryReader, block: BlockLocation, version: Version
) -> list[WaveInfo]:
    if not WAVE_COUNT.available_in(version):
        return beta.read_wave_block(reader, block, version)

    wave_reader = BinaryReader(reader.view_at(0, block.offset + block.size))
    body = _WaveBlock.read(wave_reader, block.body, base=block.offset, version=version)
    return body.waves


#
# Writing
#


def write(rwsd: Rwsd) -> bytes:
    version = rwsd.version
    has_wave_block = not WAVE_ARCHIVES.available_in(version)
    if has_wave_block != (rwsd.waves is not None):
        state = "need" if has_wave_block else "cannot have"
        raise UnsupportedError(f"RWSD version {version} files {state} a WAVE block")

    if not HAS_SECTION_TABLE.available_in(version):
        assert rwsd.waves is not None
        return _write_beta(rwsd, rwsd.waves)

    writer = BinaryWriter()
    block_count = len(_block_magics(version))
    file_size = write_file_header(
        writer, MAGIC, version, VERSIONS, HEADER_SIZE, block_count
    )
    block_directory = reserve_block_directory(writer, len(BLOCK_MAGICS))
    writer.align(HEADER_SIZE)

    with write_block(writer, "DATA", BLOCK_ALIGNMENT) as data_block:
        _DataBlock(rwsd.wsds).write(writer, base=data_block.body)

    # = when no wave block
    wave_block = BlockLocation(0, 0)
    if rwsd.waves is not None:
        wave_block = _write_wave_block(writer, rwsd.waves, version)

    fill_block_directory(writer, block_directory, [data_block, wave_block])
    writer.fill(file_size, writer.pos)

    return writer.getvalue()


def _write_wave_block(
    writer: BinaryWriter, waves: list[WaveInfo], version: Version
) -> BlockLocation:
    if not WAVE_COUNT.available_in(version):
        return beta.write_wave_block(writer, waves, version)

    with write_block(writer, "WAVE", BLOCK_ALIGNMENT) as block:
        _WaveBlock(waves).write(writer, base=block.offset, version=version)

    return block


def _write_beta(rwsd: Rwsd, waves: list[WaveInfo]) -> bytes:
    version = rwsd.version
    writer = BinaryWriter()
    block_count = len(beta.BLOCK_MAGICS)
    file_size = write_header_without_directory(
        writer, MAGIC, version, VERSIONS, block_count
    )

    wsds = [_to_beta_wsd(wsd, version) for wsd in rwsd.wsds]
    with write_block(writer, "DATA", SEQUENTIAL_BLOCK_ALIGNMENT):
        _BetaDataBlock(wsds).write(writer, base=0)

    beta.write_wave_block(writer, waves, version)

    writer.fill(file_size, writer.pos)
    return writer.getvalue()


def _block_magics(version: Version) -> tuple[str, ...]:
    if WAVE_ARCHIVES.available_in(version):
        return ("DATA",)

    return BLOCK_MAGICS


def _to_beta_wsd(wsd: Wsd, version: Version) -> _BetaWsd:
    wave_index = wsd.notes[0].wave_index if wsd.notes else 0
    expected = single_note_wsd(wave_index)
    for member in fields(Wsd):
        if getattr(wsd, member.name) != getattr(expected, member.name):
            raise unstored_error(f"Wsd.{member.name}", ENTRY_DETAILS, version)

    beta.check_wave_index(wave_index, MAGIC, version)
    return _BetaWsd(wave_index)
