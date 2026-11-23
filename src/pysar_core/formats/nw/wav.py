"""Read and write NintendoWare wave files.

read() retains channel metadata and encoded samples. write() emits the supported wave layout.
Loop state and DSP codec parameters remain encoded for the sound adapters.
"""

from dataclasses import dataclass, field, replace
from typing import ClassVar

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer
from pysar_core.binary.structs import Padding, Placement, Reserved, Struct, bool8, u8, u32
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats.nw.common import (
    DspAdpcmInfo,
    ElementType,
    FileHeader,
    ImaAdpcmInfo,
    Reference,
    aligned_starts,
    block_body,
    check_block_types,
    of_platform,
    write_block,
    write_file_header,
)
from pysar_core.formats.nw.fields import OptionalRef, RefTable
from pysar_core.platform import Family, Platform
from pysar_core.versions import Feature, Version, VersionRange, by_platform, family_versions

KIND = "WAV"
PLATFORM_VERSIONS = by_platform(
    {
        Family.CTR: VersionRange(Version(2, 0), Version(2, 1, 1)),
        Family.CAFE: VersionRange(Version(0, 1), Version(0, 1, 2)),
    }
)
VERSIONS = family_versions(PLATFORM_VERSIONS)

ORIGINAL_LOOP_START = Feature(
    "the original loop start", since={Family.CTR: Version(2, 1, 1), Family.CAFE: Version(0, 1, 2)}
)

BLOCK_TYPES = (ElementType.WAV_INFO_BLOCK, ElementType.WAV_DATA_BLOCK)

CHANNEL_ALIGNMENT = 0x20
FIRST_CHANNEL = 0x20

ENCODING_PCM8 = 0
ENCODING_PCM16 = 1
ENCODING_DSP_ADPCM = 2
ENCODING_IMA_ADPCM = 3

DSP_ADPCM_FRAME_SAMPLES = 14
DSP_ADPCM_FRAME_SIZE = 8
PCM16_SAMPLE_SIZE = 2
IMA_ADPCM_SAMPLES_PER_BYTE = 2

LOOP_TAIL_SAMPLES = {Platform.THREE_DS: 128, Platform.WII_U: 0, Platform.SWITCH: 0}

EXACT_CHANNELS = {Platform.THREE_DS: True, Platform.WII_U: False, Platform.SWITCH: False}


class ChannelInfo(Struct):
    TYPE: ClassVar[int] = ElementType.WAV_CHANNEL_INFO

    samples: Reference = field(default_factory=Reference)
    adpcm: OptionalRef[DspAdpcmInfo | ImaAdpcmInfo] = None
    padding = Reserved(4)


class WaveInfo(Struct):
    encoding: u8 = ENCODING_DSP_ADPCM
    looped: bool8 = False
    padding = Padding(2)
    sample_rate: u32 = 32000
    loop_start: u32 = 0
    loop_end: u32 = 0
    original_loop_start: u32 = 0
    channels: RefTable[ChannelInfo] = field(default_factory=list)


@dataclass(slots=True)
class Wave:
    info: WaveInfo = field(default_factory=WaveInfo)
    samples: list[bytes | memoryview] = field(default_factory=list)
    platform: Platform = Platform.THREE_DS
    version: Version = VERSIONS[Family.CTR].newest


def check_encoding(encoding: int) -> None:
    if encoding > ENCODING_IMA_ADPCM:
        raise UnsupportedError(f"unknown encoding {encoding}")


def stored_size(encoding: int, sample_count: int) -> int:
    if encoding == ENCODING_DSP_ADPCM:
        frames = -(-sample_count // DSP_ADPCM_FRAME_SAMPLES)
        return frames * DSP_ADPCM_FRAME_SIZE

    if encoding == ENCODING_IMA_ADPCM:
        return -(-sample_count // IMA_ADPCM_SAMPLES_PER_BYTE)

    if encoding == ENCODING_PCM16:
        return sample_count * PCM16_SAMPLE_SIZE

    return sample_count


def samples_in(encoding: int, size: int) -> int:
    if encoding == ENCODING_DSP_ADPCM:
        return size // DSP_ADPCM_FRAME_SIZE * DSP_ADPCM_FRAME_SAMPLES

    if encoding == ENCODING_IMA_ADPCM:
        return size * IMA_ADPCM_SAMPLES_PER_BYTE

    if encoding == ENCODING_PCM16:
        return size // PCM16_SAMPLE_SIZE

    return size


def stored_sample_count(info: WaveInfo, platform: Platform) -> int:
    tail = of_platform(LOOP_TAIL_SAMPLES, platform) if info.looped else 0
    return info.loop_end + tail


def read(data: Buffer) -> Wave:
    reader = BinaryReader(data)
    header = FileHeader.read(reader, KIND)
    header.require_version(PLATFORM_VERSIONS)
    check_block_types(header, BLOCK_TYPES)
    info_block = header.require_block(ElementType.WAV_INFO_BLOCK)
    data_block = header.require_block(ElementType.WAV_DATA_BLOCK)

    info = WaveInfo.read(block_body(reader, info_block, "INFO"), 0)
    check_encoding(info.encoding)

    if not info.channels:
        raise FormatError("the wave has no channels", offset=info_block.offset, code="bad-count")

    samples = block_body(reader, data_block, "DATA")
    starts = []
    for channel in info.channels:
        start = channel.samples.resolve(0)
        if start is None:
            raise FormatError("a channel has no samples", code="bad-offset")

        starts.append(start)

    sizes = _stored_sizes(info, header.platform, starts, samples.size)
    channel_data: list[bytes | memoryview] = [
        samples.view_at(start, size) for start, size in zip(starts, sizes, strict=True)
    ]
    return Wave(info, channel_data, header.platform, header.version)


def _stored_sizes(info: WaveInfo, platform: Platform, starts: list[int], data_end: int) -> list[int]:
    if of_platform(EXACT_CHANNELS, platform):
        size = stored_size(info.encoding, stored_sample_count(info, platform))
        return [size] * len(starts)

    ends = [*starts[1:], data_end]
    return [end - start for start, end in zip(starts, ends, strict=True)]


def write(wave: Wave) -> bytes:
    writer = BinaryWriter(wave.platform.byte_order)
    block_count = len(BLOCK_TYPES)
    header = write_file_header(writer, wave.platform, KIND, wave.version, block_count)
    slots = dict(zip(BLOCK_TYPES, header.blocks, strict=True))

    if len(wave.samples) != len(wave.info.channels):
        raise WriteError("a wave needs the samples of each of its channels")

    sizes = [len(samples) for samples in wave.samples]
    starts = aligned_starts(sizes, FIRST_CHANNEL, CHANNEL_ALIGNMENT)
    channels = [
        replace(channel, samples=Reference(ElementType.BYTE_STREAM, start))
        for channel, start in zip(wave.info.channels, starts, strict=True)
    ]
    info = replace(wave.info, channels=channels)

    with write_block(writer, slots, ElementType.WAV_INFO_BLOCK, "INFO"):
        info.write(writer, placement=Placement.BREADTH_FIRST)

    with write_block(writer, slots, ElementType.WAV_DATA_BLOCK, "DATA", padded=False):
        body = writer.pos
        for start, channel_samples in zip(starts, wave.samples, strict=True):
            writer.zeros(body + start - writer.pos)
            writer.write(channel_samples)

    writer.fill(header.file_size, writer.pos)
    return writer.getvalue()
