"""Read and write Nintendo DS wave samples.

read() loads SWAV metadata and encoded sample bytes. write() wraps a wave in a Nitro header.
The same wave records also appear inside SWAR archives without standalone file headers.
"""

from dataclasses import dataclass, field
from typing import Annotated

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer
from pysar_core.binary.structs import Kind, ReadContext, Struct, WriteContext, bool8, size_of, u8, u16, u32
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats.nitro.common import BLOCK_ALIGNMENT, FileHeader, read_blocks, write_block, write_file_header
from pysar_core.platform import ByteOrder
from pysar_core.versions import Version, VersionRange

MAGIC = "SWAV"
VERSIONS = VersionRange(Version(1, 0), Version(1, 0))

BLOCK_MAGICS = ("DATA",)

FORMAT_PCM8 = 0
FORMAT_PCM16 = 1

FORMAT_ADPCM = 2

WORD_SIZE = 4

SAMPLES_PER_WORD = {FORMAT_PCM8: 4, FORMAT_PCM16: 2, FORMAT_ADPCM: 8}

ADPCM_HEADER_WORDS = 1


class SNDWaveParam(Struct, size=0x0C):
    format: u8 = FORMAT_ADPCM
    loopflag: bool8 = False
    rate: u16 = 0
    timer: u16 = 0
    loopstart: u16 = 0
    looplen: u32 = 0


class _Samples(Kind):
    def read(self, context: ReadContext, offset: int) -> tuple[memoryview, int]:
        param: SNDWaveParam = context.field("param")
        size = sample_size(param)
        return context.reader.view_at(offset, size), offset + size

    def write(self, context: WriteContext, value: Buffer) -> None:
        param: SNDWaveParam = context.field("param")
        size = sample_size(param)
        if len(value) != size:
            raise WriteError(f"the wave's param counts 0x{size:X} bytes of samples, it has 0x{len(value):X}")

        context.writer.write(value)


class SNDWaveData(Struct):
    param: SNDWaveParam = field(default_factory=SNDWaveParam)
    samples: Annotated[bytes | memoryview, _Samples()] = b""


@dataclass(slots=True)
class Swav:
    wave: SNDWaveData = field(default_factory=SNDWaveData)
    version: Version = VERSIONS.newest


def sample_size(param: SNDWaveParam) -> int:
    return (param.loopstart + param.looplen) * WORD_SIZE


def sample_count(param: SNDWaveParam) -> int:
    words = param.loopstart + param.looplen
    if param.format == FORMAT_ADPCM:
        words = _without_adpcm_header(words, "samples")

    return words * _samples_per_word(param.format)


def loop_start_sample(param: SNDWaveParam) -> int:
    words = param.loopstart
    if param.format == FORMAT_ADPCM:
        words = _without_adpcm_header(words, "loop")

    return words * _samples_per_word(param.format)


def _samples_per_word(wave_format: int) -> int:
    samples = SAMPLES_PER_WORD.get(wave_format)
    if samples is None:
        raise UnsupportedError(f"waves of format {wave_format} are not supported")

    return samples


def _without_adpcm_header(words: int, part: str) -> int:
    if words < ADPCM_HEADER_WORDS:
        raise FormatError(f"the {part} of an IMA-ADPCM wave starts inside its header", code="bad-value")

    return words - ADPCM_HEADER_WORDS


def read(data: Buffer) -> Swav:
    reader = BinaryReader(data, ByteOrder.LITTLE)
    header = FileHeader.read(reader, MAGIC, VERSIONS)
    (data_block,) = read_blocks(reader, header, BLOCK_MAGICS)

    wave = SNDWaveData.read(reader, data_block.body)
    end = data_block.body + wave_size(wave.param)
    if end != data_block.offset + data_block.size:
        raise UnsupportedError("swav files with data after their wave are not supported", offset=end)

    return Swav(wave, header.version)


def read_wave_data(data: Buffer, offset: int = 0) -> SNDWaveData:
    return SNDWaveData.read(BinaryReader(data, ByteOrder.LITTLE), offset)


def wave_size(param: SNDWaveParam) -> int:
    return size_of(SNDWaveParam) + sample_size(param)


def write(swav: Swav) -> bytes:
    writer = BinaryWriter(ByteOrder.LITTLE)
    block_count = len(BLOCK_MAGICS)
    file_size = write_file_header(writer, MAGIC, swav.version, VERSIONS, block_count)

    with write_block(writer, "DATA", BLOCK_ALIGNMENT):
        swav.wave.write(writer)

    writer.fill(file_size, writer.pos)
    return writer.getvalue()


def write_wave_data(wave: SNDWaveData) -> bytes:
    return wave.to_bytes(byte_order=ByteOrder.LITTLE)
