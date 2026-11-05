"""Read WAV audio and write PCM WAV files.

read_wav() converts supported integer and float samples to signed 16-bit Audio. write_wav() writes that representation.
WavWriter streams interleaved samples to a seekable file. Loop endpoints in the public API are exclusive.
"""

import io
from array import array
from dataclasses import field
from typing import BinaryIO

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer
from pysar_core.binary.structs import Count, Padding, Struct, size_of, u16, u32
from pysar_core.codec import pcm
from pysar_core.codec.audio import Audio, FloatArray, SampleArray, check_loop
from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.formats import riff
from pysar_core.platform import ByteOrder

WAVE_FORMAT_PCM = 0x0001
WAVE_FORMAT_IEEE_FLOAT = 0x0003
WAVE_FORMAT_EXTENSIBLE = 0xFFFE

BITS_PER_SAMPLE = 16
SAMPLE_SIZE = BITS_PER_SAMPLE // 8
FLOAT_BITS = 32
FLOAT_SIZE = FLOAT_BITS // 8
NANOSECONDS_PER_SECOND = 1_000_000_000

MIDI_UNITY_NOTE = 60

FLUSH_SAMPLES = 1 << 20

_FLIP_SIGN = bytes(value ^ 0x80 for value in range(256))


class _Format(Struct, size=16):
    format_tag: u16 = WAVE_FORMAT_PCM
    channels: u16 = 0
    samples_per_sec: u32 = 0
    avg_bytes_per_sec: u32 = 0

    block_align: u16 = 0
    bits_per_sample: u16 = 0


class _FormatExtension(Struct, size=24):
    size: u16 = 0
    valid_bits_per_sample: u16 = 0
    channel_mask: u32 = 0
    sub_format: u16 = 0
    padding = Padding(14)


class _SampleLoop(Struct, size=24):
    identifier: u32 = 0

    type: u32 = 0
    start: u32 = 0

    end: u32 = 0
    fraction: u32 = 0

    play_count: u32 = 0


class _Sampler(Struct):
    manufacturer: u32 = 0
    product: u32 = 0

    sample_period: u32 = 0
    midi_unity_note: u32 = MIDI_UNITY_NOTE
    midi_pitch_fraction: u32 = 0
    smpte_format: u32 = 0
    smpte_offset: u32 = 0
    num_sample_loops = Count(u32, "sample_loops")
    sampler_data: u32 = 0
    sample_loops: list[_SampleLoop] = field(default_factory=list)


def read_wav(data: Buffer, *, dither: bool = False) -> Audio:
    if riff.form_type(data) != b"WAVE":
        raise FormatError(f"expected RIFF form b'WAVE', got {riff.form_type(data)!r}", offset=0)

    chunks = riff.by_id(riff.riff_chunks(data))
    if b"fmt " not in chunks or b"data" not in chunks:
        raise FormatError("wav file requires both b'fmt ' and b'data' chunks")

    channels, sample_rate = read_samples(chunks[b"fmt "], chunks[b"data"], dither=dither)

    loop = _read_loop(chunks.get(b"smpl"), len(channels[0]))
    return Audio(channels, sample_rate, loop)


def read_samples(
    format_chunk: memoryview, data_chunk: memoryview, *, dither: bool = False
) -> tuple[list[SampleArray], int]:
    format_chunk = format_chunk.cast("B") if format_chunk.c_contiguous else memoryview(format_chunk.tobytes())
    data_chunk = data_chunk.cast("B") if data_chunk.c_contiguous else memoryview(data_chunk.tobytes())
    reader = BinaryReader(format_chunk, ByteOrder.LITTLE)
    header = _Format.read(reader, 0)
    format_tag = header.format_tag
    if format_tag == WAVE_FORMAT_EXTENSIBLE:
        extension = _FormatExtension.read(reader, size_of(_Format))
        format_tag = extension.sub_format

    channel_count = header.channels
    sample_size = (header.bits_per_sample + 7) // 8
    if not channel_count:
        raise FormatError(f"wav channel count must be positive, got {channel_count}")
    if not sample_size:
        raise FormatError(f"wav bits per sample must be positive, got {header.bits_per_sample}")
    if not header.samples_per_sec:
        raise FormatError(f"wav sample rate must be positive, got {header.samples_per_sec}")
    if header.block_align != channel_count * sample_size:
        raise FormatError(f"wav block alignment is {header.block_align}, expected {channel_count * sample_size}")

    if len(data_chunk) % header.block_align:
        raise FormatError(f"wav data size {len(data_chunk)} is not a multiple of frame size {header.block_align}")

    bits = header.bits_per_sample
    samples = _to_16_bit(data_chunk, format_tag, bits, sample_size, dither)
    channels = [samples[channel::channel_count] for channel in range(channel_count)]
    return channels, header.samples_per_sec


def _to_16_bit(data: memoryview, format_tag: int, bits: int, sample_size: int, dither: bool) -> SampleArray:
    if format_tag == WAVE_FORMAT_PCM and bits == 16:
        return pcm.decode_pcm16(data, ByteOrder.LITTLE)

    if format_tag == WAVE_FORMAT_PCM and bits == 8:
        # WAV PCM8 stores silence as 0x80 instead of zero.
        return pcm.decode_pcm8(bytes(data).translate(_FLIP_SIGN))

    if format_tag == WAVE_FORMAT_PCM and bits in (24, 32):
        return pcm.decode_wide(data, sample_size, dither=dither)

    if format_tag == WAVE_FORMAT_IEEE_FLOAT and bits in (32, 64):
        return pcm.decode_float(data, sample_size, ByteOrder.LITTLE, dither=dither)

    raise UnsupportedError(f"unsupported WAV format {format_tag:#06x} with {bits}-bit samples")


def _read_loop(chunk: memoryview | None, sample_count: int) -> tuple[int, int] | None:
    if chunk is None:
        return None

    sampler = _Sampler.from_bytes(chunk, byte_order=ByteOrder.LITTLE)
    if not sampler.sample_loops:
        return None

    loop = sampler.sample_loops[0]
    if not loop.start <= loop.end < sample_count:
        raise FormatError(f"wav loop {loop.start}..{loop.end} is outside {sample_count} samples")

    return loop.start, loop.end + 1


def format_chunk(channel_count: int, sample_rate: int, *, floats: bool = False) -> bytes:
    if channel_count <= 0:
        raise ValueError(f"channel_count must be positive, got {channel_count}")
    if sample_rate <= 0:
        raise ValueError(f"sample_rate must be positive, got {sample_rate}")

    sample_size = FLOAT_SIZE if floats else SAMPLE_SIZE
    block_align = channel_count * sample_size
    header = _Format(
        format_tag=WAVE_FORMAT_IEEE_FLOAT if floats else WAVE_FORMAT_PCM,
        channels=channel_count,
        samples_per_sec=sample_rate,
        avg_bytes_per_sec=sample_rate * block_align,
        block_align=block_align,
        bits_per_sample=FLOAT_BITS if floats else BITS_PER_SAMPLE,
    )
    return header.to_bytes(byte_order=ByteOrder.LITTLE)


def write_wav(audio: Audio) -> bytes:
    audio.check()
    channel_count = audio.channel_count
    interleaved = array("h", bytes(SAMPLE_SIZE * audio.sample_count * channel_count))
    for index, channel in enumerate(audio.channels):
        interleaved[index::channel_count] = channel

    file = io.BytesIO()
    writer = WavWriter(file, channel_count, audio.sample_rate)
    writer.write(interleaved)
    writer.finish(audio.loop)
    return file.getvalue()


class WavWriter:
    """Stream interleaved PCM samples to a borrowed seekable file.

    Call finish() to patch the header after writing. The caller owns and closes the file.
    Individual writes may split frames. The complete stream must contain whole frames.
    """

    def __init__(self, file: BinaryIO, channel_count: int, sample_rate: int, *, floats: bool = False) -> None:
        self._file = file
        self._start = file.tell()
        self._channel_count = channel_count
        self._sample_rate = sample_rate
        self._floats = floats
        self._sample_size = FLOAT_SIZE if floats else SAMPLE_SIZE
        self._written = 0
        self._pending = bytearray()
        file.write(self._head(0, 0))

    def write(self, samples: SampleArray) -> None:
        if self._floats:
            raise TypeError("integer samples cannot be written to a float WAV file. Use write_floats()")

        self._add(pcm.encode_pcm16(samples, ByteOrder.LITTLE))

    def write_floats(self, samples: FloatArray) -> None:
        if not self._floats:
            raise TypeError("float samples cannot be written to an integer WAV file. Use write()")

        if pcm.NATIVE_ORDER is not ByteOrder.LITTLE:
            samples = array("f", samples)
            samples.byteswap()

        self._add(samples.tobytes())

    def finish(self, loop: tuple[int, int] | None) -> None:
        sample_count = self._written + len(self._pending) // self._sample_size
        if sample_count % self._channel_count:
            raise ValueError(f"sample count {sample_count} is not a multiple of channel count {self._channel_count}")

        check_loop(loop, sample_count // self._channel_count)
        self._flush()
        tail = BinaryWriter(ByteOrder.LITTLE)
        if loop is not None:
            start, end = loop
            sampler = _Sampler(
                sample_period=round(NANOSECONDS_PER_SECOND / self._sample_rate),
                sample_loops=[_SampleLoop(start=start, end=end - 1)],
            )
            contents = sampler.to_bytes(byte_order=ByteOrder.LITTLE)
            riff.write_chunk(tail, b"smpl", contents)

        self._file.write(tail.getvalue())
        end = self._file.tell()
        self._file.seek(self._start)
        self._file.write(self._head(self._written * self._sample_size, len(tail)))
        self._file.seek(end)

    def _add(self, data: bytes) -> None:
        self._pending += data
        if len(self._pending) >= FLUSH_SAMPLES * self._sample_size:
            self._flush()

    def _flush(self) -> None:
        self._file.write(self._pending)
        self._written += len(self._pending) // self._sample_size
        self._pending = bytearray()

    def _head(self, data_size: int, tail_size: int) -> bytes:
        block_align = self._channel_count * self._sample_size
        header = format_chunk(self._channel_count, self._sample_rate, floats=self._floats)
        writer = BinaryWriter(ByteOrder.LITTLE)
        writer.write(b"RIFF")
        size = writer.reserve("I")
        start = writer.pos
        writer.write(b"WAVE")
        riff.write_chunk(writer, b"fmt ", header)
        if self._floats:
            fact = BinaryWriter(ByteOrder.LITTLE)
            fact.u32(data_size // block_align)
            riff.write_chunk(writer, b"fact", fact.getvalue())

        writer.write(b"data")
        writer.u32(data_size)
        writer.fill(size, writer.pos - start + data_size + tail_size)
        return writer.getvalue()
