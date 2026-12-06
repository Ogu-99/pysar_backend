"""Decode WAV samples and write signed 16-bit PCM.

read_wav() converts supported PCM and floating-point input to Audio. write_wav() writes an Audio object.
WavWriter writes incrementally to a caller-owned seekable file. Public loop end positions are exclusive.
read_sampler() reads the smpl chunk samplers use for a recording's pitch and loops. pad_wav() adds silence to a
written file.

Files of more than two channels use WAVE_FORMAT_EXTENSIBLE without speaker positions. Players and DAWs treat their
channels as discrete ones.

Reading repairs what a damaged file allows, as audio editors do. wav_chunks()
reads past sizes that don't fit the file, a last frame that is cut off is
dropped, and a loop keeps the part of it that the audio still has.
"""

import io
from array import array
from collections.abc import Iterator
from dataclasses import dataclass, field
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
WAVE_FORMAT_ALAW = 0x0006
WAVE_FORMAT_MULAW = 0x0007
WAVE_FORMAT_EXTENSIBLE = 0xFFFE

DATA_CHUNK = b"data"

BITS_PER_SAMPLE = 16
SAMPLE_SIZE = BITS_PER_SAMPLE // 8
FLOAT_BITS = 32
FLOAT_SIZE = FLOAT_BITS // 8
NANOSECONDS_PER_SECOND = 1_000_000_000

MIDI_UNITY_NOTE = 60
MIDI_NOTES = range(128)
CENTS_PER_SEMITONE = 100
PITCH_FRACTION_STEPS = 1 << 32

FLUSH_SAMPLES = 1 << 20

STEREO = 2
# cbSize of WAVE_FORMAT_EXTENSIBLE
EXTENSION_SIZE = 22
# The KSDATAFORMAT_SUBTYPE GUID after its leading format tag
SUBTYPE_GUID_TAIL = bytes.fromhex("000000001000800000aa00389b71")
NO_SPEAKERS = 0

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


@dataclass(frozen=True, slots=True)
class SamplerInfo:
    """What a WAV file's smpl chunk says about playing it as an instrument.

    root_key is the MIDI note the recording plays at its own pitch. It's None when the chunk's note isn't 0-127.
    fine_tune is how many cents above root_key the recording sounds, from 0 up to just under 100.
    loops are (start, end) sample positions with exclusive ends, unchecked against the sample count.
    """

    root_key: int | None
    fine_tune: float
    loops: tuple[tuple[int, int], ...]


def wav_chunks(data: Buffer) -> Iterator[riff.Chunk]:
    """Yield a WAV file's chunks, repairing sizes that don't fit the file.

    - A RIFF size that doesn't fit the file is ignored, and the chunks are
      read up to the end of the file. Writers that can't go back to fill the
      size in leave 0 or 0xFFFFFFFF there, like ffmpeg writing to a pipe.
    - A chunk that runs past the end is cut there. That is the last chunk of
      a file that was cut off.
    - An empty data chunk that ends the file's chunks takes the bytes after
      it. A recorder that stopped early leaves its samples that way.
    - Leftover bytes that are too few for a chunk header are skipped.

    Raises:
        FormatError: If the data isn't a RIFF file of form WAVE.
    """
    view = memoryview(data)
    view = view.cast("B") if view.c_contiguous else memoryview(view.tobytes())
    if riff.form_type(view) != b"WAVE":
        raise FormatError(
            f"expected RIFF form b'WAVE', got {riff.form_type(view)!r}",
            offset=0,
            code="bad-magic",
            where="the file header",
        )

    reader = BinaryReader(view, ByteOrder.LITTLE)
    end = riff.CHUNK_HEADER_SIZE + reader.u32_at(riff.CHUNK_ID_SIZE)
    sized = riff.RIFF_HEADER_SIZE <= end <= len(view)
    if not sized:
        end = len(view)

    offset = riff.RIFF_HEADER_SIZE
    while offset + riff.CHUNK_HEADER_SIZE <= end:
        chunk_id, size = reader.unpack_at(offset, "4sI")
        start = offset + riff.CHUNK_HEADER_SIZE
        if chunk_id == DATA_CHUNK and not size and (start == end or not sized):
            end = len(view)
            size = end - start

        size = min(size, end - start)
        yield chunk_id, reader.view_at(start, size)

        offset = start + size + size % riff.CHUNK_ALIGNMENT


def read_sampler(data: Buffer) -> SamplerInfo | None:
    """Read a WAV file's smpl chunk. None if it has none or it is cut short.

    Raises:
        FormatError: If the data isn't a WAV file.
    """
    sampler = _sampler_of(riff.by_id(wav_chunks(data)).get(b"smpl"))
    if sampler is None:
        return None

    note = sampler.midi_unity_note
    fine_tune = sampler.midi_pitch_fraction * CENTS_PER_SEMITONE / PITCH_FRACTION_STEPS
    loops = tuple((loop.start, loop.end + 1) for loop in sampler.sample_loops)
    return SamplerInfo(note if note in MIDI_NOTES else None, fine_tune, loops)


def _sampler_of(chunk: memoryview | None) -> _Sampler | None:
    """Read a smpl chunk. A chunk that is cut short says nothing and is None."""
    if chunk is None:
        return None

    try:
        return _Sampler.from_bytes(chunk, byte_order=ByteOrder.LITTLE)
    except FormatError:
        return None


def read_wav(data: Buffer, *, dither: bool = False) -> Audio:
    chunks = riff.by_id(wav_chunks(data))
    if b"fmt " not in chunks or DATA_CHUNK not in chunks:
        raise FormatError("wav file requires both b'fmt ' and b'data' chunks", code="missing-section")

    channels, sample_rate = read_samples(chunks[b"fmt "], chunks[DATA_CHUNK], dither=dither)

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
        raise FormatError(f"wav channel count must be positive, got {channel_count}", code="bad-count")
    if not sample_size:
        raise FormatError(f"wav bits per sample must be positive, got {header.bits_per_sample}", code="bad-value")
    if not header.samples_per_sec:
        raise FormatError(f"wav sample rate must be positive, got {header.samples_per_sec}", code="bad-value")
    # The sample size and the channels say how long a frame is. The header's
    # block alignment repeats that and is wrong in some files. The bytes of a
    # last frame that is cut off are dropped.
    frame_size = channel_count * sample_size
    whole = len(data_chunk) - len(data_chunk) % frame_size

    bits = header.bits_per_sample
    samples = _to_16_bit(data_chunk[:whole], format_tag, bits, sample_size, dither)
    channels = [samples[channel::channel_count] for channel in range(channel_count)]
    return channels, header.samples_per_sec


def _to_16_bit(data: memoryview, format_tag: int, bits: int, sample_size: int, dither: bool) -> SampleArray:
    """Decode a data chunk of whole frames to signed 16-bit samples.

    PCM is decoded by its sample size in bytes. A depth that fills no whole
    bytes, like 12 or 20 bits, is stored from the top bit down with zeros
    below. Its samples read like those of the next whole size.
    """
    if format_tag == WAVE_FORMAT_PCM and sample_size == 2:
        return pcm.decode_pcm16(data, ByteOrder.LITTLE)

    if format_tag == WAVE_FORMAT_PCM and sample_size == 1:
        # Unsigned PCM8 silence is centered at 0x80.
        return pcm.decode_pcm8(bytes(data).translate(_FLIP_SIGN))

    if format_tag == WAVE_FORMAT_PCM and sample_size in (3, 4):
        return pcm.decode_wide(data, sample_size, dither=dither)

    if format_tag == WAVE_FORMAT_IEEE_FLOAT and bits in (32, 64):
        return pcm.decode_float(data, sample_size, ByteOrder.LITTLE, dither=dither)

    if format_tag == WAVE_FORMAT_MULAW and bits == 8:
        return pcm.decode_mu_law(data)

    if format_tag == WAVE_FORMAT_ALAW and bits == 8:
        return pcm.decode_a_law(data)

    raise UnsupportedError(f"unsupported WAV format {format_tag:#06x} with {bits}-bit samples")


def _read_loop(chunk: memoryview | None, sample_count: int) -> tuple[int, int] | None:
    """Return the first loop of a smpl chunk as (start, end) with an exclusive end.

    A loop that ends past the audio ends with it. Some writers store the
    sample after the loop as its end, and a file that was cut off lost the
    loop's end. A loop that starts past the audio is None.
    """
    sampler = _sampler_of(chunk)
    if sampler is None or not sampler.sample_loops:
        return None

    loop = sampler.sample_loops[0]
    end = min(loop.end + 1, sample_count)
    if not loop.start < end:
        return None

    return loop.start, end


def format_chunk(channel_count: int, sample_rate: int, *, floats: bool = False) -> bytes:
    if channel_count <= 0:
        raise ValueError(f"channel_count must be positive, got {channel_count}")
    if sample_rate <= 0:
        raise ValueError(f"sample_rate must be positive, got {sample_rate}")

    sample_size = FLOAT_SIZE if floats else SAMPLE_SIZE
    block_align = channel_count * sample_size
    format_tag = WAVE_FORMAT_IEEE_FLOAT if floats else WAVE_FORMAT_PCM
    bits = FLOAT_BITS if floats else BITS_PER_SAMPLE
    header = _Format(
        format_tag=format_tag if channel_count <= STEREO else WAVE_FORMAT_EXTENSIBLE,
        channels=channel_count,
        samples_per_sec=sample_rate,
        avg_bytes_per_sec=sample_rate * block_align,
        block_align=block_align,
        bits_per_sample=bits,
    )
    data = header.to_bytes(byte_order=ByteOrder.LITTLE)
    if channel_count <= STEREO:
        return data

    extension = _FormatExtension(
        size=EXTENSION_SIZE, valid_bits_per_sample=bits, channel_mask=NO_SPEAKERS, sub_format=format_tag
    )
    return data + extension.to_bytes(byte_order=ByteOrder.LITTLE)[: -len(SUBTYPE_GUID_TAIL)] + SUBTYPE_GUID_TAIL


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
    """Write PCM samples to a borrowed seekable stream.

    finish() patches the header after the final write. The caller closes the stream.
    Writes may split frames but the final sample count must contain complete frames.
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


@dataclass(frozen=True, slots=True)
class _Samples:
    # Offset of the data chunk's samples
    start: int
    size: int
    block_align: int
    bits: int
    # Offset of the fact chunk's sample count
    fact: int | None


def frame_count(file: BinaryIO) -> int:
    """Count the frames of a WAV file from its headers. Moves the file's position.

    Raises:
        FormatError: If the file isn't a WAV file with fmt and data chunks.
    """
    samples = _samples_of(file)
    return samples.size // samples.block_align


def pad_wav(file: BinaryIO, frames: int) -> None:
    """Add silence to the end of a WAV file's samples until it has frames frames.

    Chunks after the samples, like the smpl chunk of a loop, move behind the silence. Files that are as long already
    stay as they are. The file must be open for reading and writing.

    Raises:
        FormatError: If the file isn't a WAV file with fmt and data chunks.
        UnsupportedError: If its samples are 8-bit, whose silence isn't zero.
    """
    samples = _samples_of(file)
    size = frames * samples.block_align
    if size <= samples.size:
        return

    if samples.bits <= 8:
        raise UnsupportedError(f"cannot pad {samples.bits}-bit WAV samples with silence")

    end = samples.start + samples.size
    file.seek(end + samples.size % 2)
    tail = file.read()
    file.seek(end)
    file.write(bytes(size - samples.size + size % 2))
    file.write(tail)
    file.truncate()
    length = file.tell()
    file.seek(riff.CHUNK_ID_SIZE)
    file.write((length - riff.CHUNK_HEADER_SIZE).to_bytes(4, "little"))
    file.seek(samples.start - 4)
    file.write(size.to_bytes(4, "little"))
    if samples.fact is not None:
        file.seek(samples.fact)
        file.write(frames.to_bytes(4, "little"))


def _samples_of(file: BinaryIO) -> _Samples:
    file.seek(0)
    head = file.read(riff.RIFF_HEADER_SIZE)
    if riff.form_type(head) != b"WAVE":
        raise FormatError(
            f"expected RIFF form b'WAVE', got {head[riff.CHUNK_HEADER_SIZE :]!r}",
            offset=0,
            code="bad-magic",
            where="the file header",
        )

    position = riff.RIFF_HEADER_SIZE
    header = None
    fact = None
    while True:
        file.seek(position)
        chunk = file.read(riff.CHUNK_HEADER_SIZE)
        if len(chunk) < riff.CHUNK_HEADER_SIZE:
            raise FormatError("wav file has no b'data' chunk", code="missing-section")

        chunk_id, size = chunk[: riff.CHUNK_ID_SIZE], int.from_bytes(chunk[riff.CHUNK_ID_SIZE :], "little")
        contents = position + riff.CHUNK_HEADER_SIZE
        if chunk_id == b"fmt ":
            header = _Format.from_bytes(file.read(size_of(_Format)), byte_order=ByteOrder.LITTLE)
        elif chunk_id == b"fact":
            fact = contents
        elif chunk_id == b"data":
            if header is None or not header.block_align:
                raise FormatError(
                    "wav file has no b'fmt ' chunk before its samples", offset=position, code="missing-section"
                )

            return _Samples(contents, size, header.block_align, header.bits_per_sample, fact)

        position = contents + size + size % 2
