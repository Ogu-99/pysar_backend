"""Convert PCM sample formats and combine channels.

Decoders return signed 16-bit sample arrays. Encoding helpers accept the same representation and apply the requested
byte order.
"""

import sys
from array import array
from collections.abc import Sequence

from pysar_core.binary import Buffer
from pysar_core.codec import _kernels
from pysar_core.codec.audio import FloatArray, SampleArray
from pysar_core.platform import ByteOrder

NATIVE_ORDER = ByteOrder.LITTLE if sys.byteorder == "little" else ByteOrder.BIG

FLOAT_TYPES = {4: "f", 8: "d"}

# G.711 adds this to a sample before it takes the logarithm.
G711_BIAS = 0x84

_HIGH_BYTE = 1 if NATIVE_ORDER is ByteOrder.LITTLE else 0


def decode_pcm16(data: Buffer, byte_order: ByteOrder) -> SampleArray:
    samples = array("h")
    samples.frombytes(data)
    if byte_order is not NATIVE_ORDER:
        samples.byteswap()

    return samples


def encode_pcm16(samples: SampleArray, byte_order: ByteOrder) -> bytes:
    if samples.typecode != "h":
        raise ValueError(f"samples for PCM16 require array typecode 'h', got {samples.typecode!r}")

    if byte_order is NATIVE_ORDER:
        return samples.tobytes()

    swapped = array("h", samples)
    swapped.byteswap()
    return swapped.tobytes()


def decode_pcm8(data: Buffer) -> SampleArray:
    with memoryview(data).cast("B") as stored:
        widened = bytearray(2 * len(stored))
        widened[_HIGH_BYTE::2] = stored
    return decode_pcm16(widened, NATIVE_ORDER)


def encode_pcm8(samples: SampleArray) -> bytes:
    if samples.typecode != "h":
        raise ValueError(f"input for PCM8 requires array typecode 'h', got {samples.typecode!r}")

    return samples.tobytes()[_HIGH_BYTE::2]


def decode_mu_law(data: Buffer) -> SampleArray:
    """Decode G.711 mu-law bytes, the 8-bit telephone encoding of North America and Japan."""
    return _expanded(data, _MU_LAW)


def decode_a_law(data: Buffer) -> SampleArray:
    """Decode G.711 A-law bytes, the 8-bit telephone encoding of Europe."""
    return _expanded(data, _A_LAW)


def _expanded(data: Buffer, samples: Sequence[int]) -> SampleArray:
    with memoryview(data).cast("B") as stored:
        return array("h", map(samples.__getitem__, stored))


def _mu_law_sample(code: int) -> int:
    code = ~code & 0xFF
    step = ((code & 0x0F) << 3) + G711_BIAS
    magnitude = (step << (code >> 4 & 0x07)) - G711_BIAS

    return -magnitude if code & 0x80 else magnitude


def _a_law_sample(code: int) -> int:
    code ^= 0x55
    segment = code >> 4 & 0x07
    magnitude = ((code & 0x0F) << 4) + 8
    if segment:
        magnitude = (magnitude + 0x100) << (segment - 1)

    # Unlike mu-law, a set top bit is a positive sample.
    return magnitude if code & 0x80 else -magnitude


_MU_LAW = [_mu_law_sample(code) for code in range(256)]
_A_LAW = [_a_law_sample(code) for code in range(256)]


def decode_float(data: Buffer, sample_size: int, byte_order: ByteOrder, *, dither: bool = False) -> SampleArray:
    if sample_size not in FLOAT_TYPES:
        raise ValueError(f"floating-point sample_size must be 4 or 8 bytes, got {sample_size!r}")

    if byte_order is not NATIVE_ORDER:
        swapped = array(FLOAT_TYPES[sample_size])
        swapped.frombytes(memoryview(data).cast("B"))
        swapped.byteswap()
        data = memoryview(swapped)

    pcm16 = _kernels.float_to_pcm16(data, sample_size, dither)
    return decode_pcm16(pcm16, NATIVE_ORDER)


def limited_floats(samples: FloatArray, ceiling: float) -> FloatArray:
    """Return 32-bit float samples scaled down evenly so the loudest is at most ceiling."""
    if samples.typecode != "f":
        raise ValueError(f"float samples require array typecode 'f', got {samples.typecode!r}")

    limited = array("f")
    limited.frombytes(_kernels.limit_float32(samples, ceiling))
    return limited


def decode_wide(data: Buffer, sample_size: int, *, dither: bool = False) -> SampleArray:
    return decode_pcm16(_kernels.wide_to_pcm16(data, sample_size, dither), NATIVE_ORDER)


def mix_down(channels: Sequence[SampleArray]) -> SampleArray:
    count = len(channels)
    if not count:
        raise ValueError("mixing requires at least one channel, got 0")

    frame_count = len(channels[0])
    for index, channel in enumerate(channels):
        if channel.typecode != "h":
            raise ValueError(f"channel {index} requires array typecode 'h', got {channel.typecode!r}")
        if len(channel) != frame_count:
            raise ValueError(f"channel {index} has {len(channel)} samples, expected {frame_count}")

    interleaved = array("h", [0]) * (count * frame_count)
    for index, channel in enumerate(channels):
        interleaved[index::count] = channel

    return decode_pcm16(_kernels.mix_down(interleaved, count), NATIVE_ORDER)
