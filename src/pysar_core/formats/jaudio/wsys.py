"""Read and write JAudio wave-system metadata.

read() loads WSYS groups and wave records. write() rebuilds their tables and references.
Encoded samples live in AW companion files named by the groups.
"""

from dataclasses import dataclass, field

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer
from pysar_core.binary.structs import Reserved, Struct, f32, s16, u8, u16, u32
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats.jaudio.common import ALIGNMENT, OFFSET_SIZE, check_tag, encode_name
from pysar_core.platform import ByteOrder

MAGIC = b"WSYS"

HEADER_FORMAT = "4sIIIII8s"
HEADER_SIZE = 0x20
RESERVED_SIZE = 8
WINF_TAG = b"WINF"
WBCT_TAG = b"WBCT"
SCNE_TAG = b"SCNE"
WAVE_ID_LIST_TAGS = (b"C-DF", b"C-EX", b"C-ST")

WBCT_UNKNOWN = 0xFFFFFFFF

NAME_SIZE = 0x70
NAME_ENCODING = "ascii"

FORMAT_ADPCM4 = 0
FORMAT_ADPCM2 = 1
FORMAT_PCM8 = 2
FORMAT_PCM16 = 3
LOOPS = 0xFFFFFFFF
GROUP_SHIFT = 16


class Wave(Struct, size=0x2C):
    unknown: u8 = 0
    wave_format: u8 = FORMAT_ADPCM4
    base_key: u8 = 60
    padding = Reserved(1)
    sample_rate: f32 = 32000.0
    offset: u32 = 0
    length: u32 = 0
    loop_flag: u32 = 0
    loop_start: u32 = 0
    loop_end: u32 = 0
    sample_count: u32 = 0
    last: s16 = 0
    penult: s16 = 0
    padding = Reserved(4)
    unknown_0x28: u32 = 0x18

    @property
    def loops(self) -> bool:
        return self.loop_flag != 0


class WaveId(Struct, size=0x38):
    group_index: u16 = 0
    wave_id: u16 = 0
    padding = Reserved(0x30)
    unknown: u32 = 0xFFFFFFFF


@dataclass(slots=True)
class WaveGroup:
    name: str = ""
    waves: list[Wave] = field(default_factory=list)


@dataclass(slots=True)
class Scene:
    cdf: list[WaveId] = field(default_factory=list)
    cex: list[WaveId] = field(default_factory=list)
    cst: list[WaveId] = field(default_factory=list)


@dataclass(slots=True)
class Wsys:
    wsys_id: int = 0
    wave_table_size: int = 0
    groups: list[WaveGroup] = field(default_factory=list)
    scenes: list[Scene] = field(default_factory=list)
    source: bytes | None = field(default=None, repr=False, compare=False)

    def wave_ids(self) -> dict[int, tuple[int, int]]:
        found = {}
        for group_index, scene in enumerate(self.scenes):
            for wave_index, wave_id in enumerate(scene.cdf):
                found[wave_id.wave_id] = (group_index, wave_index)

        return found


def is_wsys(data: Buffer) -> bool:
    return bytes(data[: len(MAGIC)]) == MAGIC


def read(data: Buffer) -> Wsys:
    wsys = _read(data)
    wsys.source = bytes(data)
    return wsys


def check_layout(wsys: Wsys) -> None:
    source = wsys.source
    if source is None:
        return

    if _write(_read(source)) != source:
        raise UnsupportedError("wsys files laid out otherwise aren't supported")

    wsys.source = None


def _read(data: Buffer) -> Wsys:
    if not is_wsys(data):
        raise FormatError("not a WSYS: it doesn't start with WSYS", code="bad-magic", where="the file header")

    reader = BinaryReader(data, ByteOrder.BIG)
    header = reader.unpack_at(0, HEADER_FORMAT)
    _, size, wsys_id, wave_table_size, winf, wbct, reserved = header
    if size != reader.size:
        raise FormatError(
            f"the WSYS says it's {size} bytes, but has {reader.size}",
            code="truncated" if size > reader.size else "bad-layout",
        )

    if any(reserved):
        raise UnsupportedError(
            "wsys files with reserved bytes that aren't zero aren't supported",
            code="bad-value",
            where="the file header",
        )

    wsys = Wsys(wsys_id, wave_table_size)
    check_tag(reader, winf, WINF_TAG)
    for offset in _read_offsets(reader, winf + len(WINF_TAG)):
        wsys.groups.append(_read_group(reader, offset))

    check_tag(reader, wbct, WBCT_TAG)
    if reader.u32_at(wbct + len(WBCT_TAG)) != WBCT_UNKNOWN:
        raise UnsupportedError(
            "wsys files with another value after WBCT aren't supported", offset=wbct, code="bad-value"
        )

    for offset in _read_offsets(reader, wbct + len(WBCT_TAG) + OFFSET_SIZE):
        wsys.scenes.append(_read_scene(reader, offset))

    return wsys


def _read_group(reader: BinaryReader, offset: int) -> WaveGroup:
    raw_name = reader.bytes_at(offset, NAME_SIZE)
    name = raw_name.split(b"\0")[0]
    try:
        group = WaveGroup(name.decode(NAME_ENCODING))
    except UnicodeDecodeError as error:
        raise FormatError("the name of a wave group isn't ASCII", offset=offset, code="bad-string") from error

    for wave_offset in _read_offsets(reader, offset + NAME_SIZE):
        group.waves.append(Wave.read(reader, wave_offset))

    return group


def _read_scene(reader: BinaryReader, offset: int) -> Scene:
    check_tag(reader, offset, SCNE_TAG)
    position = offset + len(SCNE_TAG) + 2 * OFFSET_SIZE
    lists = reader.unpack_at(position, "III")
    scene = Scene()
    for tag, list_offset, wave_ids in zip(WAVE_ID_LIST_TAGS, lists, (scene.cdf, scene.cex, scene.cst), strict=True):
        check_tag(reader, list_offset, tag)
        for wave_id_offset in _read_offsets(reader, list_offset + len(tag)):
            wave_ids.append(WaveId.read(reader, wave_id_offset))

    return scene


def _read_offsets(reader: BinaryReader, position: int) -> list[int]:
    count = reader.u32_at(position)
    records = reader.unpack_records_at(position + OFFSET_SIZE, "I", count)
    return [offset for (offset,) in records]


def write(wsys: Wsys) -> bytes:
    check_layout(wsys)
    return _write(wsys)


def _write(wsys: Wsys) -> bytes:
    writer = BinaryWriter(ByteOrder.BIG)
    writer.write(MAGIC)
    size = writer.reserve("I")
    writer.pack("II", wsys.wsys_id, wsys.wave_table_size)
    tables = writer.reserve("II")
    writer.zeros(RESERVED_SIZE)

    groups = [_write_group(writer, group) for group in wsys.groups]

    writer.align(ALIGNMENT)
    winf = writer.pos
    writer.write(WINF_TAG)
    _write_offsets(writer, groups)

    scenes = [_write_scene(writer, scene) for scene in wsys.scenes]

    writer.align(ALIGNMENT)
    wbct = writer.pos
    writer.write(WBCT_TAG)
    writer.u32(WBCT_UNKNOWN)
    _write_offsets(writer, scenes)
    writer.fill(tables, winf, wbct)
    writer.fill(size, writer.pos)
    return writer.getvalue()


def _write_group(writer: BinaryWriter, group: WaveGroup) -> int:
    writer.align(ALIGNMENT)
    waves = []
    for wave in group.waves:
        waves.append(writer.pos)
        wave.write(writer)

    writer.align(ALIGNMENT)
    start = writer.pos
    name = encode_name(group.name)
    if len(name) >= NAME_SIZE:
        raise WriteError(f"wave archive names cannot exceed {NAME_SIZE - 1} bytes")

    writer.write(name.ljust(NAME_SIZE, b"\0"))
    _write_offsets(writer, waves)
    return start


def _write_scene(writer: BinaryWriter, scene: Scene) -> int:
    lists = (scene.cdf, scene.cex, scene.cst)
    writer.align(ALIGNMENT)
    offsets: list[list[int]] = []
    for wave_ids in lists:
        offsets.append([])
        for wave_id in wave_ids:
            offsets[-1].append(writer.pos)
            wave_id.write(writer)

    list_starts = []
    for tag, list_offsets in zip(WAVE_ID_LIST_TAGS, offsets, strict=True):
        writer.align(ALIGNMENT)
        list_starts.append(writer.pos)
        writer.write(tag)
        _write_offsets(writer, list_offsets)

    writer.align(ALIGNMENT)
    start = writer.pos
    writer.write(SCNE_TAG)
    writer.zeros(2 * OFFSET_SIZE)
    writer.pack("III", *list_starts)
    return start


def _write_offsets(writer: BinaryWriter, offsets: list[int]) -> None:
    writer.u32(len(offsets))
    for offset in offsets:
        writer.u32(offset)
