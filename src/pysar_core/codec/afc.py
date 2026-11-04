import os
from array import array
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial

from pysar_core.binary import Buffer
from pysar_core.codec import _afc, pcm
from pysar_core.codec.audio import Audio, SampleArray, check_writable
from pysar_core.codec.channels import PCM8_SAMPLE_SIZE, PCM16_SAMPLE_SIZE, PcmDecoder
from pysar_core.errors import UnsupportedError
from pysar_core.formats.jaudio import afc as afc_stream
from pysar_core.formats.jaudio import strm, wsys
from pysar_core.platform import ByteOrder

SAMPLES_PER_FRAME = 16
# The size of a frame by the bits of its residuals.
FRAME_SIZES = {4: 9, 2: 5}

WAVE_BITS = {wsys.FORMAT_ADPCM4: 4, wsys.FORMAT_ADPCM2: 2}

Samples = SampleArray | bytes | bytearray | memoryview | Iterable[int]


@dataclass(frozen=True, slots=True)
class EncodedWave:
    data: bytes
    sample_count: int
    last: int = 0
    penult: int = 0


#
# Sizes
#


def frame_size(bits: int) -> int:
    size = FRAME_SIZES.get(bits)
    if size is None:
        raise ValueError(f"AFC residuals have 4 or 2 bits, not {bits}")

    return size


def frame_count(sample_count: int) -> int:
    return (sample_count + SAMPLES_PER_FRAME - 1) // SAMPLES_PER_FRAME


def byte_count(sample_count: int, bits: int = 4) -> int:
    return frame_count(sample_count) * frame_size(bits)


#
# Decoding and encoding
#


def decode(
    data: Buffer,
    sample_count: int,
    *,
    bits: int = 4,
    start_sample: int = 0,
    hist1: int = 0,
    hist2: int = 0,
) -> SampleArray:
    samples, _, _ = decode_with_history(
        data,
        sample_count,
        bits=bits,
        start_sample=start_sample,
        hist1=hist1,
        hist2=hist2,
    )
    return samples


def decode_with_history(
    data: Buffer,
    sample_count: int,
    *,
    bits: int = 4,
    start_sample: int = 0,
    hist1: int = 0,
    hist2: int = 0,
) -> tuple[SampleArray, int, int]:
    decoded, hist1, hist2 = _afc.decode(
        data, sample_count, bits, start_sample, hist1, hist2
    )
    return pcm.decode_pcm16(decoded, pcm.NATIVE_ORDER), hist1, hist2


def loop_history(data: Buffer, loop_start: int, *, bits: int = 4) -> tuple[int, int]:
    frame_start = loop_start // SAMPLES_PER_FRAME * SAMPLES_PER_FRAME
    _, last, penult = decode_with_history(data, frame_start, bits=bits)
    return last, penult


def encode(
    samples: Samples,
    *,
    bits: int = 4,
    closely: bool = False,
    hist1: int = 0,
    hist2: int = 0,
    plain_frame: int | None = None,
) -> bytes:
    data, _, _ = encode_with_history(
        samples,
        bits=bits,
        closely=closely,
        hist1=hist1,
        hist2=hist2,
        plain_frame=plain_frame,
    )
    return data


def encode_with_history(
    samples: Samples,
    *,
    bits: int = 4,
    closely: bool = False,
    hist1: int = 0,
    hist2: int = 0,
    plain_frame: int | None = None,
) -> tuple[bytes, int, int]:
    if plain_frame is not None and plain_frame < 0:
        raise ValueError(f"There's no frame {plain_frame}")

    plain = -1 if plain_frame is None else plain_frame
    return _afc.encode(_as_bytes(samples), bits, hist1, hist2, closely, plain)


def encode_channels(
    channels: Sequence[Samples], *, bits: int = 4, closely: bool = False
) -> list[bytes]:
    workers = max(1, min(len(channels), os.cpu_count() or 1))
    channel_encoding = partial(encode, bits=bits, closely=closely)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(channel_encoding, channels))


def _as_bytes(samples: Samples) -> memoryview:
    if isinstance(samples, array | bytes | bytearray | memoryview):
        view = memoryview(samples)
    else:
        view = memoryview(array("h", samples))

    # Raw bytes are taken as holding 16-bit samples already
    if view.format not in ("h", "B", "b", "c"):
        message = f"Expected 16-bit samples, got data of format {view.format!r}"
        raise TypeError(message)

    return view.cast("B")


#
# Waves
#


def decode_wave_samples(
    wave_format: int, data: Buffer, sample_count: int
) -> SampleArray:
    bits = WAVE_BITS.get(wave_format)
    if bits is not None:
        return decode(data, sample_count, bits=bits)

    if wave_format == wsys.FORMAT_PCM8:
        decoder = PcmDecoder(PCM8_SAMPLE_SIZE, ByteOrder.BIG)
    elif wave_format == wsys.FORMAT_PCM16:
        decoder = PcmDecoder(PCM16_SAMPLE_SIZE, ByteOrder.BIG)
    else:
        raise UnsupportedError(f"Wave format {wave_format} is not supported.")

    return decoder.decode(data, sample_count)


def decode_wave(wave: wsys.Wave, data: Buffer) -> Audio:
    count = wave.loop_end if wave.loops else wave.sample_count
    samples = decode_wave_samples(wave.wave_format, data, count)
    loop = (wave.loop_start, wave.loop_end) if wave.loops else None
    return Audio([samples], round(wave.sample_rate), loop)


def encode_wave(
    samples: Samples,
    wave_format: int = wsys.FORMAT_ADPCM4,
    *,
    loop_start: int | None = None,
    closely: bool = False,
) -> EncodedWave:
    raw = _as_bytes(samples)
    count = len(raw) // 2
    if loop_start is not None and not 0 <= loop_start < count:
        raise ValueError(f"Loop start {loop_start} is outside the {count} samples")

    bits = WAVE_BITS.get(wave_format)
    if bits is None:
        data = _encode_pcm(raw, wave_format)
        return EncodedWave(data, count)

    data = encode(raw, bits=bits, closely=closely)
    if loop_start is None:
        return EncodedWave(data, count)

    return EncodedWave(data, count, *loop_history(data, loop_start, bits=bits))


def _encode_pcm(raw: memoryview, wave_format: int) -> bytes:
    samples = pcm.decode_pcm16(raw, pcm.NATIVE_ORDER)
    if wave_format == wsys.FORMAT_PCM8:
        return pcm.encode_pcm8(samples)

    if wave_format == wsys.FORMAT_PCM16:
        return pcm.encode_pcm16(samples, ByteOrder.BIG)

    raise UnsupportedError(f"Waves of the format {wave_format} aren't supported")


#
# Streams
#


def decode_stream(stream: strm.Strm) -> Audio:
    header = stream.header
    channels = []
    for channel in range(header.channels):
        if header.format == strm.FORMAT_PCM16:
            data = strm.channel_data(stream, channel)
            samples = pcm.decode_pcm16(data[: 2 * header.sample_count], ByteOrder.BIG)
        else:
            samples = _decode_adpcm4_channel(stream, channel)

        channels.append(samples)

    loop = (header.loop_start, header.loop_end) if header.loops else None
    return Audio(channels, header.sample_rate, loop)


def _decode_adpcm4_channel(stream: strm.Strm, channel: int) -> SampleArray:
    header = stream.header
    data = strm.channel_data(stream, channel)
    samples = array("h")
    hist1 = hist2 = 0
    position = 0
    for block in stream.blocks:
        frames = block.size // frame_size(4)
        count = min(frames * SAMPLES_PER_FRAME, header.sample_count - len(samples))
        if count <= 0:
            break

        part = memoryview(data)[position : position + block.size]
        decoded, hist1, hist2 = decode_with_history(
            part, count, hist1=hist1, hist2=hist2
        )
        samples += decoded
        position += block.size

    return samples


def encode_stream(audio: Audio, strm_format: int = strm.FORMAT_PCM16, *, closely: bool = False) -> strm.Strm:
    audio.check()
    if strm_format == strm.FORMAT_PCM16:
        channels = [
            pcm.encode_pcm16(channel, ByteOrder.BIG) for channel in audio.channels
        ]
        return strm.build(channels, audio.sample_rate, loop=audio.loop)

    if strm_format != strm.FORMAT_ADPCM4:
        message = f"JAudio2 streams of the format {strm_format} can't be written"
        raise UnsupportedError(message)

    loop_start = None if audio.loop is None else audio.loop[0]
    encoding = partial(_encode_adpcm4_channel, loop_start=loop_start, closely=closely)
    workers = max(1, min(audio.channel_count, os.cpu_count() or 1))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        encoded = list(pool.map(encoding, audio.channels))

    return strm.build_adpcm4(
        [frames for frames, _ in encoded],
        [histories for _, histories in encoded],
        audio.sample_count,
        audio.sample_rate,
        loop=audio.loop,
    )


def _encode_adpcm4_channel(
    samples: Samples, *, loop_start: int | None, closely: bool
) -> tuple[bytes, list[strm.History]]:
    raw = bytes(_as_bytes(samples))
    raw += bytes(-len(raw) % (2 * SAMPLES_PER_FRAME))
    plain = None if loop_start is None else loop_start // SAMPLES_PER_FRAME
    block_size = 2 * strm.ADPCM4_BLOCK_SAMPLES
    parts = []
    histories = []
    hist1 = hist2 = 0
    for start in range(0, len(raw), block_size):

        frame = None if plain is None else plain - start // 2 // SAMPLES_PER_FRAME
        if frame is not None and not 0 <= frame < strm.ADPCM4_BLOCK_FRAMES:
            frame = None

        part, hist1, hist2 = encode_with_history(
            raw[start : start + block_size],
            closely=closely,
            hist1=hist1,
            hist2=hist2,
            plain_frame=frame,
        )
        parts.append(part)
        histories.append((hist1, hist2))

    return b"".join(parts), histories


def decode_afc_stream(stream: afc_stream.AfcStream) -> Audio:
    header = stream.header
    channels = [
        decode(afc_stream.channel_frames(stream, channel), header.sample_count)
        for channel in range(afc_stream.CHANNELS)
    ]
    loop = (header.loop_start, header.sample_count) if header.loops else None
    return Audio(channels, header.sample_rate, loop)


def encode_afc_stream(audio: Audio, *, closely: bool = False) -> afc_stream.AfcStream:
    check_writable(audio, "stream")
    if audio.channel_count != afc_stream.CHANNELS:
        count = audio.channel_count
        raise UnsupportedError(f"JAudio1 streams are stereo, not of {count} channels")

    frames = encode_channels(audio.channels, closely=closely)
    loop_start = None if audio.loop is None else audio.loop[0]
    return afc_stream.build(
        frames, audio.sample_count, audio.sample_rate, loop_start=loop_start
    )
