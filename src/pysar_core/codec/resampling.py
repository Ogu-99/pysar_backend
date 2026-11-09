"""Resample complete audio or consecutive interleaved PCM blocks.

resampled() preserves loop positions at the new rate. resampled_floats() does the same for interleaved 32-bit float
frames with the same filter. fitted_loop() tells how both fit a loop to the new rate. StreamResampler keeps filter state
across calls and must be flushed to retrieve its final samples.
"""

import math
from array import array

from pysar_core.binary import Buffer
from pysar_core.codec import _kernels, pcm
from pysar_core.codec.audio import Audio, FloatArray, SampleArray

FLOAT_SIZE = 4


def resampled(audio: Audio, sample_rate: int) -> Audio:
    """Resample audio without changing its channels or loop duration.

    Returns the input object when the rate is unchanged. Otherwise the result owns new sample arrays.
    """
    audio.check()
    if sample_rate <= 0:
        raise ValueError(f"output sample_rate must be positive, got {sample_rate!r}")

    if audio.sample_rate == sample_rate:
        return audio

    if audio.loop is None:
        channels = [_resampled_channel(channel, audio.sample_rate, sample_rate) for channel in audio.channels]
        return Audio(channels, sample_rate)

    start, end = audio.loop
    rate, padding, new_loop = fitted_loop(audio.loop, audio.sample_rate, sample_rate)
    channels = []
    for channel in audio.channels:
        data = _resampled_channel(channel[:end] + array("h", [0]) * padding, audio.sample_rate, rate, (start, end))
        channels.append(data[: new_loop[1]])

    return Audio(channels, sample_rate, new_loop)


def resampled_floats(
    frames: FloatArray, channel_count: int, from_rate: float, to_rate: float, loop: tuple[int, int] | None = None
) -> tuple[FloatArray, tuple[int, int] | None]:
    """Resample interleaved 32-bit float frames and their loop like resampled().

    Returns the input object when the rates match. Otherwise the result owns a new array.

    Args:
        loop: Start and exclusive end in frames.
    """
    if frames.typecode != "f":
        raise ValueError(f"float frames require array typecode 'f', got {frames.typecode!r}")

    if from_rate == to_rate:
        return frames, loop

    if loop is None:
        return _float_frames(_kernels.resample_floats(frames, channel_count, from_rate, to_rate)), None

    start, end = loop
    rate, padding, new_loop = fitted_loop(loop, from_rate, to_rate)
    kept = frames[: end * channel_count] + array("f", bytes(FLOAT_SIZE * padding * channel_count))
    data = _kernels.resample_floats(kept, channel_count, from_rate, rate, start, end)
    return _float_frames(memoryview(data)[: new_loop[1] * channel_count * FLOAT_SIZE]), new_loop


def fitted_loop(loop: tuple[float, float], from_rate: float, to_rate: float) -> tuple[float, int, tuple[int, int]]:
    """Fit a loop to a whole number of samples at to_rate.

    Resampling to the returned rate moves the loop onto the returned one exactly. Its start and end can fall between
    samples, like those of a stream played at another rate.

    Returns:
        The rate to resample to in place of to_rate, the samples to add after the loop end and the new loop.
    """
    start, end = loop
    length = max(round((end - start) * to_rate / from_rate), 1)

    ratio = length / (end - start)

    new_start = math.ceil(start * ratio)
    new_end = new_start + length

    padding = max(math.ceil(new_end / ratio - end), 0)
    return from_rate * ratio, padding, (new_start, new_end)


def _float_frames(data: Buffer) -> FloatArray:
    frames = array("f")
    frames.frombytes(data)
    return frames


def _resampled_channel(
    samples: SampleArray, from_rate: float, to_rate: float, loop: tuple[int, int] = (0, 0)
) -> SampleArray:
    data = _kernels.resample(samples, from_rate, to_rate, *loop)
    return pcm.decode_pcm16(data, pcm.NATIVE_ORDER)


class StreamResampler:
    """Resample interleaved signed 16-bit PCM across consecutive calls.

    Delay is measured in seconds. delay_frames counts input frames. Output buffers use native byte order.
    Instances accept one caller at a time.
    """

    def __init__(self, from_rate: float, to_rate: float, channel_count: int) -> None:
        self._from_rate = from_rate
        self._stream = _kernels.resample_stream_new(from_rate, to_rate, channel_count)
        self._delay_frames = _kernels.resample_stream_delay(self._stream)

    @property
    def delay_frames(self) -> int:
        return self._delay_frames

    @property
    def delay(self) -> float:
        return self._delay_frames / self._from_rate

    def process(self, frames: SampleArray | Buffer) -> bytes:
        with memoryview(frames) as view:
            if view.format not in ("h", "B", "b", "c"):
                raise TypeError(f"expected signed 16-bit samples or PCM16 bytes, got buffer format {view.format!r}")
            with view.cast("B") as raw:
                return _kernels.resample_stream_process(self._stream, raw)

    def flush(self) -> bytes:
        return _kernels.resample_stream_flush(self._stream)

    def reset(self) -> None:
        _kernels.resample_stream_reset(self._stream)
