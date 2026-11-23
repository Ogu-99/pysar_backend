"""Decode and encode Downloadable Sounds banks.

read_dls() accepts Level 1 and Level 2 data. write_dls() emits Level 2 collections with signed 16-bit PCM samples.
The convert.downloadable_sounds package maps these file records to game instruments.

Connection scales use 16.16 fixed point. Time values use timecents. Pitch values use cents.
Pan and sustain use tenths of a percent. Gain values use tenths of a decibel with negative attenuation.
"""

from array import array
from collections.abc import Iterable
from dataclasses import dataclass, field

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer
from pysar_core.binary.structs import Struct, s16, s32, size_of, u16, u32
from pysar_core.codec import pcm
from pysar_core.codec.audio import SampleArray
from pysar_core.errors import FormatError
from pysar_core.formats import riff, wav
from pysar_core.platform import ByteOrder
from pysar_core.sequence.commands import MAX_KEY, MIDDLE_C

DEFAULT_NAME = "DLS"

F_INSTRUMENT_DRUMS = 0x80000000
MIDI_MASK = 0x7F
BANK_MSB_SHIFT = 8

F_RGN_OPTION_SELFNONEXCLUSIVE = 0x0001

F_WAVELINK_PHASE_MASTER = 0x0001
WAVELINK_CHANNEL_LEFT = 0x0001
WAVELINK_CHANNEL_RIGHT = 0x0002

WLOOP_TYPE_FORWARD = 0
WLOOP_TYPE_RELEASE = 1

CONN_SRC_NONE = 0x0000
CONN_SRC_KEYONVELOCITY = 0x0002
CONN_SRC_KEYNUMBER = 0x0003
CONN_SRC_VIBRATO = 0x0009
CONN_SRC_CC1 = 0x0081

CONN_DST_GAIN = 0x0001
CONN_DST_PITCH = 0x0003
CONN_DST_PAN = 0x0004
CONN_DST_LFO_FREQUENCY = 0x0104
CONN_DST_LFO_STARTDELAY = 0x0105
CONN_DST_VIB_FREQUENCY = 0x0114
CONN_DST_VIB_STARTDELAY = 0x0115
CONN_DST_EG1_ATTACKTIME = 0x0206
CONN_DST_EG1_DECAYTIME = 0x0207
CONN_DST_EG1_RELEASETIME = 0x0209
CONN_DST_EG1_SUSTAINLEVEL = 0x020A
CONN_DST_EG1_DELAYTIME = 0x020B
CONN_DST_EG1_HOLDTIME = 0x020C
CONN_DST_EG1_SHUTDOWNTIME = 0x020D
CONN_DST_EG2_ATTACKTIME = 0x030A
CONN_DST_EG2_DECAYTIME = 0x030B
CONN_DST_EG2_RELEASETIME = 0x030D
CONN_DST_EG2_SUSTAINLEVEL = 0x030E
CONN_DST_EG2_DELAYTIME = 0x030F
CONN_DST_EG2_HOLDTIME = 0x0310

CONN_TRN_NONE = 0x0000
CONN_TRN_CONCAVE = 0x0001

SCALE_ONE = 0x10000
ZERO_TIME = -0x80000000

BYTES_PER_SAMPLE = 2
CUE_SIZE = 4


class _CollectionHeader(Struct, packed=True, size=4):
    instruments: u32 = 0


class _InstrumentHeader(Struct, packed=True, size=12):
    regions: u32 = 0

    bank: u32 = 0
    instrument: u32 = 0


class _RegionHeader(Struct, packed=True, size=12):
    key_low: u16 = 0
    key_high: u16 = MAX_KEY
    velocity_low: u16 = 0
    velocity_high: u16 = MAX_KEY
    options: u16 = 0

    key_group: u16 = 0


class _WaveSampleHeader(Struct, packed=True, size=20):
    size: u32 = 20
    unity_note: u16 = MIDDLE_C
    fine_tune: s16 = 0
    attenuation: s32 = 0
    options: u32 = 0
    sample_loops: u32 = 0


class _WaveSampleLoop(Struct, packed=True, size=16):
    size: u32 = 16
    loop_type: u32 = WLOOP_TYPE_FORWARD
    loop_start: u32 = 0
    loop_length: u32 = 0


class _WaveLink(Struct, packed=True, size=12):
    options: u16 = 0
    phase_group: u16 = 0
    channel: u32 = WAVELINK_CHANNEL_LEFT

    table_index: u32 = 0


class _ConnectionList(Struct, packed=True, size=8):
    size: u32 = 8
    connections: u32 = 0


class Connection(Struct, packed=True, size=12):
    """Route a modulation source through a 16.16 fixed-point scale."""

    source: u16 = CONN_SRC_NONE
    control: u16 = CONN_SRC_NONE
    destination: u16 = 0
    transform: u16 = CONN_TRN_NONE
    scale: s32 = 0


class _PoolTable(Struct, packed=True, size=8):
    size: u32 = 8
    cues: u32 = 0


@dataclass(slots=True)
class WaveSample:
    """Keep wsmp tuning and loop metadata.

    fine_tune uses cents. attenuation is signed 16.16 in tenths of a decibel.
    The loop pair contains its sample start and sample length.
    """

    unity_note: int = MIDDLE_C
    fine_tune: int = 0

    attenuation: int = 0

    loop: tuple[int, int] | None = None
    loop_type: int = WLOOP_TYPE_FORWARD


@dataclass(slots=True)
class Region:
    """Select a sample for a key and velocity interval.

    wave is an index into the collection's wave pool. A nonzero phase_group associates stereo channels.
    None inherits sample settings from the wave or articulation from the instrument.
    """

    keys: range
    velocities: range

    wave: int
    options: int = 0
    key_group: int = 0

    channel: int = WAVELINK_CHANNEL_LEFT
    phase_group: int = 0
    link_options: int = 0

    sample: WaveSample | None = None

    articulation: list[Connection] | None = None


@dataclass(slots=True)
class Instrument:
    name: str
    program: int
    bank_msb: int = 0
    bank_lsb: int = 0
    drums: bool = False
    regions: list[Region] = field(default_factory=list)
    articulation: list[Connection] | None = None


@dataclass(slots=True)
class Wave:
    """Keep signed 16-bit PCM channels with a sample rate in Hz."""

    name: str
    channels: list[SampleArray]
    sample_rate: int
    sample: WaveSample | None = None


@dataclass(slots=True)
class Collection:
    name: str = DEFAULT_NAME
    instruments: list[Instrument] = field(default_factory=list)
    waves: list[Wave] = field(default_factory=list)
    software: str | None = None
    comment: str | None = None


Chunks = list[riff.Chunk]


def read_dls(data: Buffer) -> Collection:
    if riff.form_type(data) != b"DLS ":
        raise FormatError(
            f"expected RIFF form b'DLS ', got {riff.form_type(data)!r}",
            offset=0,
            code="bad-magic",
            where="the file header",
        )

    chunks = list(riff.riff_chunks(data))
    found = riff.by_id(chunks)
    lists = _lists(chunks)
    if b"lins" not in lists or b"wvpl" not in lists or b"ptbl" not in found:
        raise FormatError("dls file requires b'lins' and b'wvpl' lists plus a b'ptbl' chunk", code="missing-section")

    waves = _read_waves(found[b"ptbl"], lists[b"wvpl"])
    instruments = [_read_instrument(items) for form, items in _sublists(lists[b"lins"]) if form == b"ins "]
    for instrument in instruments:
        for region in instrument.regions:
            if region.wave >= len(waves):
                raise FormatError(
                    f"instrument {instrument.name!r} references wave {region.wave}, have {len(waves)} waves",
                    code="bad-reference",
                )

    info = riff.by_id(lists.get(b"INFO", []))
    name = riff.text(info[b"INAM"]) if b"INAM" in info else DEFAULT_NAME
    comment = riff.text(info[b"ICMT"]) if b"ICMT" in info else None
    software = riff.text(info[b"ISFT"]) if b"ISFT" in info else None
    return Collection(name, instruments, waves, software=software, comment=comment)


def _lists(chunks: Iterable[riff.Chunk]) -> dict[bytes, Chunks]:
    """Index LIST chunks by form type. Duplicate forms retain their first list."""
    found: dict[bytes, Chunks] = {}
    for form, items in _sublists(chunks):
        found.setdefault(form, items)

    return found


def _sublists(chunks: Iterable[riff.Chunk]) -> list[tuple[bytes, Chunks]]:
    return [riff.list_items(contents) for chunk_id, contents in chunks if chunk_id == b"LIST"]


def _read_waves(pool_table: memoryview, pool: Chunks) -> list[Wave]:
    reader = BinaryReader(pool_table, ByteOrder.LITTLE)
    header = _PoolTable.read(reader, 0)
    if not size_of(_PoolTable) <= header.size <= len(pool_table):
        raise FormatError(
            f"dls pool table header size {header.size} is outside {size_of(_PoolTable)}..{len(pool_table)}",
            code="bad-layout",
        )
    if header.size + header.cues * CUE_SIZE > len(pool_table):
        raise FormatError(f"dls pool table has {header.cues} cues beyond its {len(pool_table)} bytes", code="bad-count")

    starts: dict[int, Chunks] = {}
    offset = 0
    for chunk_id, contents in pool:
        if chunk_id == b"LIST":
            form, items = riff.list_items(contents)
            if form == b"wave":
                starts[offset] = items

        size = riff.CHUNK_HEADER_SIZE + len(contents)
        offset += size + size % riff.CHUNK_ALIGNMENT

    waves = []
    for cue in range(header.cues):
        start = reader.u32_at(header.size + cue * CUE_SIZE)
        if start not in starts:
            raise FormatError(f"dls cue {cue} points to offset {start}, expected a wave boundary", code="bad-offset")

        waves.append(_read_wave(starts[start]))

    return waves


def _read_wave(items: Chunks) -> Wave:
    found = riff.by_id(items)
    if b"fmt " not in found or b"data" not in found:
        raise FormatError("dls wave requires both b'fmt ' and b'data' chunks", code="missing-section")

    channels, sample_rate = wav.read_samples(found[b"fmt "], found[b"data"])
    sample = _read_sample(found[b"wsmp"]) if b"wsmp" in found else None
    return Wave(_name(items), channels, sample_rate, sample)


def _read_instrument(items: Chunks) -> Instrument:
    found = riff.by_id(items)
    if b"insh" not in found:
        raise FormatError("dls instrument has no b'insh' header", code="missing-section")

    header = _InstrumentHeader.read(BinaryReader(found[b"insh"], ByteOrder.LITTLE), 0)
    lists = _lists(items)
    regions = [
        _read_region(region_items)
        for form, region_items in _sublists(lists.get(b"lrgn", []))
        if form in (b"rgn ", b"rgn2")
    ]
    return Instrument(
        _name(items),
        program=header.instrument & MIDI_MASK,
        bank_msb=header.bank >> BANK_MSB_SHIFT & MIDI_MASK,
        bank_lsb=header.bank & MIDI_MASK,
        drums=bool(header.bank & F_INSTRUMENT_DRUMS),
        regions=regions,
        articulation=_read_articulation(lists),
    )


def _read_region(items: Chunks) -> Region:
    found = riff.by_id(items)
    if b"rgnh" not in found or b"wlnk" not in found:
        raise FormatError("dls region requires a b'rgnh' header and b'wlnk' wave link", code="missing-section")

    header = _RegionHeader.read(BinaryReader(found[b"rgnh"], ByteOrder.LITTLE), 0)
    link = _WaveLink.read(BinaryReader(found[b"wlnk"], ByteOrder.LITTLE), 0)
    keys = range(header.key_low, header.key_high + 1)
    velocities = range(header.velocity_low, header.velocity_high + 1)
    for label, values in (("keys", keys), ("velocities", velocities)):
        if not values or values.stop > MAX_KEY + 1:
            raise FormatError(
                f"dls region {label} {values.start}..{values.stop - 1} are outside 0..{MAX_KEY}", code="bad-value"
            )

    sample = _read_sample(found[b"wsmp"]) if b"wsmp" in found else None
    return Region(
        keys,
        velocities,
        link.table_index,
        options=header.options,
        key_group=header.key_group,
        channel=link.channel,
        phase_group=link.phase_group,
        link_options=link.options,
        sample=sample,
        articulation=_read_articulation(_lists(items)),
    )


def _read_sample(contents: memoryview) -> WaveSample:
    reader = BinaryReader(contents, ByteOrder.LITTLE)
    header = _WaveSampleHeader.read(reader, 0)
    if not size_of(_WaveSampleHeader) <= header.size <= len(contents):
        raise FormatError(
            f"dls wsmp header size {header.size} is outside {size_of(_WaveSampleHeader)}..{len(contents)}",
            code="bad-layout",
        )

    sample = WaveSample(header.unity_note, header.fine_tune, header.attenuation)

    if header.sample_loops:
        loop = _WaveSampleLoop.read(reader, header.size)
        sample.loop = (loop.loop_start, loop.loop_length)
        sample.loop_type = loop.loop_type

    return sample


def _read_articulation(lists: dict[bytes, Chunks]) -> list[Connection] | None:
    """Prefer Level 2 articulation. Read Level 1 when Level 2 is absent. None means neither is present."""
    items = lists.get(b"lar2", lists.get(b"lart"))
    if items is None:
        return None

    connections = []
    for chunk_id, contents in items:
        if chunk_id not in (b"art1", b"art2"):
            continue

        reader = BinaryReader(contents, ByteOrder.LITTLE)
        header = _ConnectionList.read(reader, 0)
        block_size = size_of(Connection)
        if not size_of(_ConnectionList) <= header.size <= len(contents):
            raise FormatError(
                f"dls articulation header size {header.size} is outside 8..{len(contents)}", code="bad-layout"
            )
        if header.size + header.connections * block_size > len(contents):
            raise FormatError(
                f"dls articulation has {header.connections} connections beyond its {len(contents)} bytes",
                code="bad-count",
            )

        connections += [
            Connection.read(reader, header.size + index * block_size) for index in range(header.connections)
        ]

    return connections


def _name(items: Chunks) -> str:
    info = riff.by_id(_lists(items).get(b"INFO", []))
    return riff.text(info[b"INAM"]) if b"INAM" in info else ""


def write_dls(collection: Collection) -> bytes:
    pool = BinaryWriter(ByteOrder.LITTLE)
    starts = []
    for wave in collection.waves:
        starts.append(pool.pos)
        _write_wave(pool, wave)

    writer = BinaryWriter(ByteOrder.LITTLE)
    with riff.write_list(writer, b"RIFF", b"DLS "):
        header = _CollectionHeader(len(collection.instruments))
        riff.write_chunk(writer, b"colh", header.to_bytes(byte_order=ByteOrder.LITTLE))
        with riff.write_list(writer, b"LIST", b"lins"):
            for instrument in collection.instruments:
                _write_instrument(writer, instrument)

        table = BinaryWriter(ByteOrder.LITTLE)
        _PoolTable(cues=len(starts)).write(table)
        for start in starts:
            table.u32(start)

        riff.write_chunk(writer, b"ptbl", table.getvalue())
        with riff.write_list(writer, b"LIST", b"wvpl"):
            writer.write(pool.getvalue())

        with riff.write_list(writer, b"LIST", b"INFO"):
            riff.write_chunk(writer, b"INAM", riff.zstr(collection.name))
            if collection.comment is not None:
                riff.write_chunk(writer, b"ICMT", riff.zstr(collection.comment))

            if collection.software is not None:
                riff.write_chunk(writer, b"ISFT", riff.zstr(collection.software))

    return writer.getvalue()


def _write_instrument(writer: BinaryWriter, instrument: Instrument) -> None:
    bank = instrument.bank_msb << BANK_MSB_SHIFT | instrument.bank_lsb
    if instrument.drums:
        bank |= F_INSTRUMENT_DRUMS

    header = _InstrumentHeader(len(instrument.regions), bank, instrument.program)
    with riff.write_list(writer, b"LIST", b"ins "):
        riff.write_chunk(writer, b"insh", header.to_bytes(byte_order=ByteOrder.LITTLE))
        with riff.write_list(writer, b"LIST", b"lrgn"):
            for region in instrument.regions:
                _write_region(writer, region)

        if instrument.articulation is not None:
            _write_articulation(writer, instrument.articulation)

        _write_name(writer, instrument.name)


def _write_region(writer: BinaryWriter, region: Region) -> None:
    keys, velocities = region.keys, region.velocities
    header = _RegionHeader(
        keys.start, keys.stop - 1, velocities.start, velocities.stop - 1, region.options, region.key_group
    )
    link = _WaveLink(region.link_options, region.phase_group, region.channel, region.wave)
    with riff.write_list(writer, b"LIST", b"rgn2"):
        riff.write_chunk(writer, b"rgnh", header.to_bytes(byte_order=ByteOrder.LITTLE))
        if region.sample is not None:
            _write_sample(writer, region.sample)

        riff.write_chunk(writer, b"wlnk", link.to_bytes(byte_order=ByteOrder.LITTLE))
        if region.articulation is not None:
            _write_articulation(writer, region.articulation)


def _write_sample(writer: BinaryWriter, sample: WaveSample) -> None:
    contents = BinaryWriter(ByteOrder.LITTLE)
    header = _WaveSampleHeader(
        unity_note=sample.unity_note,
        fine_tune=sample.fine_tune,
        attenuation=sample.attenuation,
        sample_loops=0 if sample.loop is None else 1,
    )
    header.write(contents)
    if sample.loop is not None:
        start, length = sample.loop
        _WaveSampleLoop(loop_type=sample.loop_type, loop_start=start, loop_length=length).write(contents)

    riff.write_chunk(writer, b"wsmp", contents.getvalue())


def _write_articulation(writer: BinaryWriter, connections: list[Connection]) -> None:
    contents = BinaryWriter(ByteOrder.LITTLE)
    _ConnectionList(connections=len(connections)).write(contents)
    for connection in connections:
        connection.write(contents)

    with riff.write_list(writer, b"LIST", b"lar2"):
        riff.write_chunk(writer, b"art2", contents.getvalue())


def _write_wave(writer: BinaryWriter, wave: Wave) -> None:
    channel_count = len(wave.channels)
    size = BYTES_PER_SAMPLE * len(wave.channels[0]) * channel_count
    interleaved = array("h", bytes(size))
    for index, channel in enumerate(wave.channels):
        interleaved[index::channel_count] = channel

    # Place format metadata first for DLS players that require it before the samples.
    with riff.write_list(writer, b"LIST", b"wave"):
        riff.write_chunk(writer, b"fmt ", wav.format_chunk(channel_count, wave.sample_rate))
        if wave.sample is not None:
            _write_sample(writer, wave.sample)

        riff.write_chunk(writer, b"data", pcm.encode_pcm16(interleaved, ByteOrder.LITTLE))
        _write_name(writer, wave.name)


def _write_name(writer: BinaryWriter, name: str) -> None:
    with riff.write_list(writer, b"LIST", b"INFO"):
        riff.write_chunk(writer, b"INAM", riff.zstr(name))
