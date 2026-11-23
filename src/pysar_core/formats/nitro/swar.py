"""Read and write Nintendo DS wave archives.

read() loads embedded wave records in stored index order. write() rebuilds their offset table.
Instrument banks address these waves through the archive indexes stored in SDAT.
"""

from dataclasses import dataclass, field

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer
from pysar_core.binary.structs import Count, Reserved, Struct, offset_of, size_of, u32
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats.nitro.common import BLOCK_ALIGNMENT, FileHeader, read_blocks, write_block, write_file_header
from pysar_core.formats.nitro.swav import SNDWaveParam, wave_size
from pysar_core.platform import ByteOrder
from pysar_core.versions import Version, VersionRange

MAGIC = "SWAR"
VERSIONS = VersionRange(Version(1, 0), Version(1, 0))

BLOCK_MAGICS = ("DATA",)

WAVE_OFFSET_SIZE = 4


class SNDWaveArc(Struct):
    top_link = Reserved(4)
    padding = Reserved(0x1C)
    wave_count = Count(u32, "wave_offset")
    wave_offset: list[u32] = field(default_factory=list)


@dataclass(slots=True)
class Swar:
    waves: list[bytes | memoryview] = field(default_factory=list)
    version: Version = VERSIONS.newest


def read(data: Buffer) -> Swar:
    reader = BinaryReader(data, ByteOrder.LITTLE)
    header = FileHeader.read(reader, MAGIC, VERSIONS)
    (data_block,) = read_blocks(reader, header, BLOCK_MAGICS)
    table = SNDWaveArc.read(reader, data_block.body)

    waves: list[bytes | memoryview] = []
    position = _first_wave(data_block.body, len(table.wave_offset))
    for offset in table.wave_offset:
        if offset != position:
            raise UnsupportedError(
                "waves that don't follow each other in the order of the table are not supported", offset=offset
            )

        size = wave_size(SNDWaveParam.read(reader, offset))
        waves.append(reader.view_at(offset, size))
        position += size

    end = data_block.offset + data_block.size
    if position > end:
        raise FormatError("the waves run past the DATA block", offset=end, code="bad-offset", where="the DATA block")

    if position < end:
        raise UnsupportedError("swar files with data after their last wave are not supported", offset=position)

    return Swar(waves, header.version)


def write(swar: Swar) -> bytes:
    for index, wave in enumerate(swar.waves):
        _check_wave(wave, index)

    writer = BinaryWriter(ByteOrder.LITTLE)
    block_count = len(BLOCK_MAGICS)
    file_size = write_file_header(writer, MAGIC, swar.version, VERSIONS, block_count)

    with write_block(writer, "DATA", BLOCK_ALIGNMENT) as data_block:
        offsets = []
        position = _first_wave(data_block.body, len(swar.waves))
        for wave in swar.waves:
            offsets.append(position)
            position += len(wave)

        SNDWaveArc(offsets).write(writer)
        for wave in swar.waves:
            writer.write(wave)

    writer.fill(file_size, writer.pos)
    return writer.getvalue()


def _check_wave(wave: Buffer, index: int) -> None:
    if len(wave) < size_of(SNDWaveParam):
        raise WriteError(f"wave {index} is shorter than an SNDWaveParam")

    param = SNDWaveParam.from_bytes(wave, byte_order=ByteOrder.LITTLE)
    size = wave_size(param)
    if len(wave) != size:
        raise WriteError(f"wave {index} takes 0x{size:X} bytes, but has 0x{len(wave):X}")


def _first_wave(body: int, wave_count: int) -> int:
    return body + offset_of(SNDWaveArc, "wave_offset") + wave_count * WAVE_OFFSET_SIZE
