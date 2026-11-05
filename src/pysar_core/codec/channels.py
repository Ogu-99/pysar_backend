"""Decode consecutive PCM or DSP-ADPCM channel blocks.

Container decoders use PcmDecoder or DspAdpcmDecoder for each channel. The DSP decoder carries its predictor history
across successful calls.
"""

from collections.abc import Sequence

from pysar_core.binary import Buffer
from pysar_core.codec import dsp_adpcm, pcm
from pysar_core.codec.audio import SampleArray
from pysar_core.errors import FormatError
from pysar_core.platform import ByteOrder

History = tuple[int, int]

PCM8_SAMPLE_SIZE = 1
PCM16_SAMPLE_SIZE = 2

CHANNELS_PER_TRACK = 2


class DspAdpcmDecoder:
    def __init__(self, coefficients: Sequence[int], history: History) -> None:
        self.coefficients = coefficients
        self.history = history

    def decode(self, data: Buffer, count: int) -> SampleArray:
        hist1, hist2 = self.history
        try:
            samples, hist1, hist2 = dsp_adpcm.decode_with_history(
                data, self.coefficients, count, hist1=hist1, hist2=hist2
            )
        except ValueError as error:
            raise FormatError(f"cannot decode {count!r} DSP-ADPCM samples") from error

        self.history = (hist1, hist2)
        return samples


class PcmDecoder:
    def __init__(self, sample_size: int, byte_order: ByteOrder) -> None:
        if sample_size not in (PCM8_SAMPLE_SIZE, PCM16_SAMPLE_SIZE):
            raise ValueError(f"sample_size for PCM must be 1 or 2 bytes, got {sample_size!r}")

        self.sample_size = sample_size
        self.byte_order = byte_order

    def decode(self, data: Buffer, count: int) -> SampleArray:
        if count < 0:
            raise ValueError(f"sample count for PCM must be nonnegative, got {count!r}")

        with memoryview(data).cast("B") as stored:
            size = count * self.sample_size
            if len(stored) < size:
                raise FormatError(f"sample data for PCM has {len(stored)} bytes, expected {size} for {count} samples")

            with stored[:size] as samples:
                if self.sample_size == PCM16_SAMPLE_SIZE:
                    return pcm.decode_pcm16(samples, self.byte_order)

                return pcm.decode_pcm8(samples)


ChannelDecoder = DspAdpcmDecoder | PcmDecoder


def stereo_pairs(channel_count: int) -> list[list[int]]:
    indices = list(range(channel_count))
    track_starts = range(0, channel_count, CHANNELS_PER_TRACK)
    return [indices[first : first + CHANNELS_PER_TRACK] for first in track_starts]
