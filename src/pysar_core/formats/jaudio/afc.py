"""Read and write stereo AFC streams used by JAudio1.

read() validates stream headers and retains encoded sample frames. build() creates a stream from encoded channels.
Channel helpers interleave or select complete AFC frames without decoding them.
"""

import struct
from collections.abc import Sequence
from dataclasses import dataclass, field, replace

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, align_up
from pysar_core.binary.structs import Reserved, Struct, s32, size_of, u16, u32
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats.jaudio.common import ALIGNMENT
from pysar_core.platform import ByteOrder

FORMAT_PCM16 = 2
FORMAT_PCM8 = 3
FORMAT_ADPCM = 4
FORMAT_ADPCM4X = 5
CHANNELS = 2
FRAME_SIZE = 9
FRAME_SAMPLES = 16

FRAME_RATE = 30
SAMPLE_RATE_MAX = 0xFFFF

LOOPS = 1

IDENTIFYING_FORMAT = ">IIHHH"
IDENTIFYING_SIZE = 0x10


class AfcHeader(Struct, size=0x20):
    data_size: u32 = 0
    sample_count: u32 = 0
    sample_rate: u16 = 44100
    audio_format: u16 = FORMAT_ADPCM
    frame_samples: u16 = FRAME_SAMPLES
    frame_rate: u16 = FRAME_RATE
    loop_flag: s32 = 0
    loop_start: s32 = 0
    padding = Reserved(8)

    @property
    def loops(self) -> bool:
        return self.loop_flag != 0


HEADER_SIZE = size_of(AfcHeader)


@dataclass(slots=True)
class AfcStream:
    header: AfcHeader = field(default_factory=AfcHeader)
    data: bytes | memoryview = b""


def frame_count(sample_count: int) -> int:
    return (sample_count + FRAME_SAMPLES - 1) // FRAME_SAMPLES


def data_size(sample_count: int) -> int:
    return frame_count(sample_count) * FRAME_SIZE * CHANNELS


def is_afc(data: Buffer) -> bool:
    if len(data) < IDENTIFYING_SIZE:
        return False

    values: tuple[int, ...] = struct.unpack_from(IDENTIFYING_FORMAT, data)
    size, count, rate, audio_format, frame_samples = values
    return (
        count > 0
        and rate > 0
        and audio_format == FORMAT_ADPCM
        and frame_samples == FRAME_SAMPLES
        and size == data_size(count)
    )


def file_size(data: Buffer) -> int:
    size = BinaryReader(data, ByteOrder.BIG).u32_at(0)
    return align_up(HEADER_SIZE + size, ALIGNMENT)


def channel_frames(stream: AfcStream, channel: int) -> bytes:
    if not 0 <= channel < CHANNELS:
        raise ValueError(f"streams have no channel {channel}")

    view = memoryview(stream.data).cast("B")
    count = len(view) // (FRAME_SIZE * CHANNELS)
    frames = bytearray(count * FRAME_SIZE)

    for index in range(FRAME_SIZE):
        start = channel * FRAME_SIZE + index
        frames[index::FRAME_SIZE] = bytes(view[start :: FRAME_SIZE * CHANNELS])

    return bytes(frames)


def interleave(channels: Sequence[Buffer]) -> bytes:
    if len(channels) != CHANNELS:
        raise WriteError(f"streams have {CHANNELS} channels, not {len(channels)}")

    sizes = {len(channel) for channel in channels}
    size = sizes.pop()
    if sizes or size % FRAME_SIZE:
        raise WriteError("both channels of a stream need the same whole frames")

    data = bytearray(size * CHANNELS)
    for channel, frames in enumerate(channels):
        view = memoryview(frames).cast("B")
        for index in range(FRAME_SIZE):
            start = channel * FRAME_SIZE + index
            data[start :: FRAME_SIZE * CHANNELS] = bytes(view[index::FRAME_SIZE])

    return bytes(data)


def read(data: Buffer) -> AfcStream:
    reader = BinaryReader(data, ByteOrder.BIG)
    header = AfcHeader.read(reader, 0)
    _check_header(header)
    end = HEADER_SIZE + header.data_size
    if end > reader.size:
        raise FormatError(f"the stream says it's 0x{end:X} bytes, but has 0x{reader.size:X}", code="truncated")

    padding = reader.view_at(end, reader.size - end)
    if reader.size != align_up(end, ALIGNMENT) or any(padding):
        raise UnsupportedError("streams with data after their frames aren't supported", offset=end, code="bad-layout")

    return AfcStream(header, reader.view_at(HEADER_SIZE, header.data_size))


def _check_header(header: AfcHeader) -> None:
    if header.audio_format != FORMAT_ADPCM:
        raise UnsupportedError(f"afc streams of the format {header.audio_format} aren't supported")

    if header.frame_samples != FRAME_SAMPLES:
        raise UnsupportedError("afc ADPCM frames must contain 16 samples", code="bad-value")

    if header.sample_rate == 0:
        raise FormatError("the AFC sample rate must be greater than zero", code="bad-value")

    if header.data_size != data_size(header.sample_count):
        raise UnsupportedError(
            f"streams whose frames take 0x{header.data_size:X} bytes for {header.sample_count} samples "
            "aren't supported",
            code="bad-count",
        )

    if header.loops and not 0 <= header.loop_start < header.sample_count:
        raise FormatError(
            f"the stream's loop starts at {header.loop_start}, outside its {header.sample_count} samples",
            code="bad-value",
        )


def write(stream: AfcStream) -> bytes:
    header = replace(stream.header, data_size=len(stream.data))
    expected = data_size(header.sample_count)
    if header.data_size != expected:
        raise WriteError(
            f"the frames of {header.sample_count} samples take 0x{expected:X} bytes, not 0x{header.data_size:X}"
        )

    _check_header(header)
    writer = BinaryWriter(ByteOrder.BIG)
    header.write(writer)
    writer.write(stream.data)
    writer.align(ALIGNMENT)
    return writer.getvalue()


def build(
    channels: Sequence[Buffer], sample_count: int, sample_rate: int, *, loop_start: int | None = None
) -> AfcStream:
    if not 0 < sample_rate <= SAMPLE_RATE_MAX:
        raise WriteError(f"streams play at up to {SAMPLE_RATE_MAX} Hz, not {sample_rate}")

    if loop_start is not None and not 0 <= loop_start < sample_count:
        raise WriteError(f"the loop start {loop_start} is outside the {sample_count} samples")

    data = interleave(channels)
    if len(data) != data_size(sample_count):
        raise WriteError(
            f"the channels hold {len(data) // CHANNELS} bytes of frames each, not those of {sample_count} samples"
        )

    header = AfcHeader(
        len(data), sample_count, sample_rate, loop_flag=0 if loop_start is None else LOOPS, loop_start=loop_start or 0
    )
    return AfcStream(header, data)
