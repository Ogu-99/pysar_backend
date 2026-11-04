import os
from array import array
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial

from pysar_core.binary import Buffer
from pysar_core.codec import _kernels, pcm
from pysar_core.codec.audio import SampleArray

FRAME_SIZE = 8
SAMPLES_PER_FRAME = 14
NIBBLES_PER_FRAME = 2 * FRAME_SIZE

HEADER_SIZE = 1
HEADER_NIBBLES = 2 * HEADER_SIZE

Samples = SampleArray | bytes | bytearray | memoryview | Iterable[int]


@dataclass(frozen=True, slots=True)
class DecoderState:
    predictor_scale: int
    hist1: int
    hist2: int


@dataclass(frozen=True, slots=True)
class Encoded:
    data: bytes
    coefficients: tuple[int, ...]
    sample_count: int
    loop_state: DecoderState | None = None

    @property
    def initial_state(self) -> DecoderState:
        header = self.data[0] if self.data else 0
        return DecoderState(header, 0, 0)


#
# Decoding
#


def decode(
    data: Buffer,
    coefficients: Sequence[int],
    sample_count: int,
    *,
    start_sample: int = 0,
    hist1: int = 0,
    hist2: int = 0,
) -> SampleArray:
    samples, _, _ = decode_with_history(
        data,
        coefficients,
        sample_count,
        start_sample=start_sample,
        hist1=hist1,
        hist2=hist2,
    )
    return samples


def decode_with_history(
    data: Buffer,
    coefficients: Sequence[int],
    sample_count: int,
    *,
    start_sample: int = 0,
    hist1: int = 0,
    hist2: int = 0,
) -> tuple[SampleArray, int, int]:
    decoded, hist1, hist2 = _kernels.decode(
        data, coefficients, sample_count, start_sample, hist1, hist2
    )
    return pcm.decode_pcm16(decoded, pcm.NATIVE_ORDER), hist1, hist2


def state_at(
    data: Buffer,
    coefficients: Sequence[int],
    sample: int,
    *,
    hist1: int = 0,
    hist2: int = 0,
) -> DecoderState:
    with memoryview(data).cast("B") as stored:
        header_offset = sample // SAMPLES_PER_FRAME * FRAME_SIZE
        if not 0 <= header_offset < len(stored):
            raise ValueError(f"DSP-ADPCM sample {sample} is outside the encoded data.")

        _, hist1, hist2 = decode_with_history(
            stored, coefficients, sample, hist1=hist1, hist2=hist2
        )
        return DecoderState(stored[header_offset], hist1, hist2)


#
# Encoding
#


def encode(
    samples: Samples,
    *,
    coefficients: Sequence[int] | None = None,
    loop_start: int | None = None,
    closely: bool = False,
) -> Encoded:
    with _as_bytes(samples) as raw:
        sample_count = len(raw) // 2  # 16-bit samples
        if loop_start is not None and not 0 <= loop_start < sample_count:
            raise ValueError(
                f"Cannot encode DSP-ADPCM audio because loop start {loop_start} "
                f"is outside its {sample_count} samples."
            )

        if coefficients is None:
            coefficients = _kernels.calculate_coefficients(raw)

        data = _kernels.encode(raw, coefficients, closely=closely)

    loop_state = None
    if loop_start is not None:
        loop_state = state_at(data, coefficients, loop_start)

    return Encoded(data, tuple(coefficients), sample_count, loop_state)


def encode_channels(
    channels: Sequence[Samples],
    *,
    loop_start: int | None = None,
    closely: bool = False,
) -> list[Encoded]:
    workers = max(1, min(len(channels), os.cpu_count() or 1))
    channel_encoding = partial(encode, loop_start=loop_start, closely=closely)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(channel_encoding, channels))


def calculate_coefficients(samples: Samples) -> tuple[int, ...]:
    with _as_bytes(samples) as raw:
        return tuple(_kernels.calculate_coefficients(raw))


def _as_bytes(samples: Samples) -> memoryview:
    if isinstance(samples, array | bytes | bytearray | memoryview):
        view = memoryview(samples)
    else:
        view = memoryview(array("h", samples))

    with view:
        if view.format not in ("h", "B", "b", "c"):
            raise TypeError(
                "DSP-ADPCM encoding requires signed 16-bit samples or PCM16 bytes, "
                f"not buffer format {view.format!r}."
            )

        return view.cast("B")


#
# Sizes and addresses
#


def frame_count(sample_count: int) -> int:
    return (sample_count + SAMPLES_PER_FRAME - 1) // SAMPLES_PER_FRAME


def byte_count(sample_count: int) -> int:
    return frame_count(sample_count) * FRAME_SIZE


def used_byte_count(sample_count: int) -> int:
    frames, rest = divmod(sample_count, SAMPLES_PER_FRAME)
    size = frames * FRAME_SIZE
    if rest:
        size += HEADER_SIZE + (rest + 1) // 2

    return size


def nibble_address(sample: int) -> int:
    frame, index = divmod(sample, SAMPLES_PER_FRAME)
    return frame * NIBBLES_PER_FRAME + HEADER_NIBBLES + index


def sample_index(address: int) -> int:
    frame, nibble = divmod(address, NIBBLES_PER_FRAME)
    return frame * SAMPLES_PER_FRAME + nibble - HEADER_NIBBLES
