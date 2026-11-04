import math
from array import array

from pysar_core.binary import Buffer
from pysar_core.codec import _kernels, pcm
from pysar_core.codec.audio import Audio, SampleArray


def resampled(audio: Audio, sample_rate: int) -> Audio:
    audio.check()
    if sample_rate <= 0:
        raise ValueError(f"The output sample rate must be positive, not {sample_rate}.")

    if audio.sample_rate == sample_rate:
        return audio

    if audio.loop is None:
        channels = [
            _resampled_channel(channel, audio.sample_rate, sample_rate)
            for channel in audio.channels
        ]
        return Audio(channels, sample_rate)

    start, end = audio.loop
    length = max(round((end - start) * sample_rate / audio.sample_rate), 1)

    ratio = length / (end - start)

    new_start = math.ceil(start * ratio)
    new_end = new_start + length

    padding = max(math.ceil(new_end / ratio) - end, 0)
    channels = []
    for channel in audio.channels:
        data = _resampled_channel(
            channel[:end] + array("h", [0]) * padding,
            audio.sample_rate,
            audio.sample_rate * ratio,
            (start, end),
        )
        channels.append(data[:new_end])

    return Audio(channels, sample_rate, (new_start, new_end))


def _resampled_channel(
    samples: SampleArray,
    from_rate: float,
    to_rate: float,
    loop: tuple[int, int] = (0, 0),
) -> SampleArray:
    data = _kernels.resample(samples, from_rate, to_rate, *loop)
    return pcm.decode_pcm16(data, pcm.NATIVE_ORDER)


class StreamResampler:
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
                raise TypeError("Stream resampling requires signed 16-bit samples or PCM16 bytes")
            with view.cast("B") as raw:
                return _kernels.resample_stream_process(self._stream, raw)

    def flush(self) -> bytes:
        return _kernels.resample_stream_flush(self._stream)

    def reset(self) -> None:
        _kernels.resample_stream_reset(self._stream)
