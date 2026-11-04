import sys
from array import array
from collections.abc import Sequence

from pysar_core.binary import Buffer
from pysar_core.codec import _kernels
from pysar_core.codec.audio import SampleArray
from pysar_core.platform import ByteOrder

NATIVE_ORDER = ByteOrder.LITTLE if sys.byteorder == "little" else ByteOrder.BIG

FLOAT_TYPES = {4: "f", 8: "d"}

_HIGH_BYTE = 1 if NATIVE_ORDER is ByteOrder.LITTLE else 0


def decode_pcm16(data: Buffer, byte_order: ByteOrder) -> SampleArray:
    samples = array("h")
    samples.frombytes(data)
    if byte_order is not NATIVE_ORDER:
        samples.byteswap()

    return samples


def encode_pcm16(samples: SampleArray, byte_order: ByteOrder) -> bytes:
    if samples.typecode != "h":
        raise ValueError("PCM16 encoding requires signed 16-bit sample arrays.")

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
        raise ValueError("PCM8 encoding requires signed 16-bit sample arrays.")

    return samples.tobytes()[_HIGH_BYTE::2]


def decode_float(data: Buffer, sample_size: int, byte_order: ByteOrder, *, dither: bool = False) -> SampleArray:
    if sample_size not in FLOAT_TYPES:
        raise ValueError(f"Floating-point samples must be 4 or 8 bytes long, not {sample_size}")

    if byte_order is not NATIVE_ORDER:
        swapped = array(FLOAT_TYPES[sample_size])
        swapped.frombytes(memoryview(data).cast("B"))
        swapped.byteswap()
        data = memoryview(swapped)

    pcm16 = _kernels.float_to_pcm16(data, sample_size, dither)
    return decode_pcm16(pcm16, NATIVE_ORDER)


def decode_wide(data: Buffer, sample_size: int, *, dither: bool = False) -> SampleArray:
    return decode_pcm16(_kernels.wide_to_pcm16(data, sample_size, dither), NATIVE_ORDER)


def mix_down(channels: Sequence[SampleArray]) -> SampleArray:
    count = len(channels)
    if not count:
        raise ValueError("Mixing audio needs at least one channel.")

    if any(channel.typecode != "h" for channel in channels):
        raise ValueError("Mixing audio requires signed 16-bit sample arrays.")

    frame_count = len(channels[0])
    if any(len(channel) != frame_count for channel in channels):
        raise ValueError("All audio channels need the same number of samples.")

    interleaved = array("h", [0]) * (count * frame_count)
    for index, channel in enumerate(channels):
        interleaved[index::count] = channel

    return decode_pcm16(_kernels.mix_down(interleaved, count), NATIVE_ORDER)
