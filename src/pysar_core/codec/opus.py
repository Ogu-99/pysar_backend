"""Encode and decode Nintendo Opus packet streams.

Encoder and Decoder wrap native codec state. encode() produces 20 ms packets. decode() removes codec delay and returns
the requested sample count per channel.
"""

from array import array
from collections.abc import Iterable
from dataclasses import dataclass

from pysar_core.binary import Buffer
from pysar_core.codec import _opus
from pysar_core.codec.audio import Audio, SampleArray


class Encoder:
    def __init__(self, sample_rate: int, channels: int = 1, *, bitrate: int = 128000) -> None:
        self._state, self.lookahead = _opus.encoder(sample_rate, channels, bitrate)
        self.final_range = 0

    def encode(self, samples: SampleArray | Buffer) -> bytes:
        with memoryview(samples) as view:
            if view.format not in ("h", "B", "b", "c"):
                raise TypeError(f"expected signed 16-bit samples or PCM16 bytes, got buffer format {view.format!r}")
            with view.cast("B") as raw:
                packet, self.final_range = _opus.encode(self._state, raw)
        return packet


class Decoder:
    def __init__(self, sample_rate: int, channels: int = 1) -> None:
        self._state = _opus.decoder(sample_rate, channels)

    def decode(self, packet: Buffer) -> SampleArray:
        samples = array("h")
        samples.frombytes(_opus.decode(self._state, packet))
        return samples


@dataclass(frozen=True, slots=True)
class EncodedAudio:
    packets: tuple[bytes, ...]
    ranges: tuple[int, ...]
    sample_rate: int
    channels: int
    pre_skip: int
    sample_count: int


def encode(audio: Audio, *, bitrate: int = 128000) -> EncodedAudio:
    audio.check()
    encoder = Encoder(audio.sample_rate, audio.channel_count, bitrate=bitrate)
    frame_size = audio.sample_rate // 50
    packets = []
    ranges = []

    for start in range(0, audio.sample_count + encoder.lookahead, frame_size):
        interleaved = array("h", [0]) * (frame_size * audio.channel_count)
        count = min(frame_size, max(0, audio.sample_count - start))
        for channel, samples in enumerate(audio.channels):
            interleaved[channel : count * audio.channel_count : audio.channel_count] = samples[start : start + count]
        packets.append(encoder.encode(interleaved))
        ranges.append(encoder.final_range)
    return EncodedAudio(
        tuple(packets), tuple(ranges), audio.sample_rate, audio.channel_count, encoder.lookahead, audio.sample_count
    )


def decode(
    packets: Iterable[Buffer],
    sample_rate: int,
    channels: int = 1,
    *,
    pre_skip: int = 0,
    sample_count: int | None = None,
) -> Audio:
    if pre_skip < 0:
        raise ValueError(f"pre_skip must be nonnegative, got {pre_skip!r}")
    if sample_count is not None and sample_count < 0:
        raise ValueError(f"sample_count must be nonnegative, got {sample_count!r}")

    decoder = Decoder(sample_rate, channels)
    result = [array("h") for _ in range(channels)]
    skip = pre_skip

    if sample_count == 0 and not skip:
        return Audio(result, sample_rate)

    for packet in packets:
        interleaved = decoder.decode(packet)
        count = len(interleaved) // channels
        dropped = min(skip, count)
        skip -= dropped
        end = count
        if sample_count is not None:
            end = min(end, dropped + sample_count - len(result[0]))
        for channel in range(channels):
            result[channel].extend(interleaved[dropped * channels + channel : end * channels : channels])

        if sample_count is not None and len(result[0]) >= sample_count and not skip:
            break
    if skip:
        raise ValueError(f"pre_skip {pre_skip!r} exceeds the packets' {pre_skip - skip} decoded samples")
    if sample_count is not None and len(result[0]) != sample_count:
        raise ValueError(f"decoded {len(result[0])} Opus samples after pre_skip {pre_skip}, expected {sample_count}")

    return Audio(result, sample_rate)


def packet_samples(packet: Buffer, sample_rate: int = 48000) -> int:
    return _opus.packet_samples(packet, sample_rate)
