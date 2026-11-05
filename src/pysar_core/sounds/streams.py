"""Describe decoded streams and their channel routing.

Stream combines Audio with track settings. StreamLayout and StreamTiming expose metadata without decoding samples. Loop
indices and sample counts refer to frames per channel.
"""

from dataclasses import dataclass

from pysar_core.codec import channels
from pysar_core.codec.audio import Audio
from pysar_core.platform import Family, Platform
from pysar_core.sequence.commands import FULL_VOLUME, PAN_CENTER

# A cutoff of 64 disables the engine's low-pass filter.
LPF_OPEN = 64


@dataclass(frozen=True, slots=True)
class StreamTrack:
    channels: tuple[int, ...]
    volume: int = FULL_VOLUME
    pan: int = PAN_CENTER
    lpf_freq: int = LPF_OPEN
    biquad_type: int = 0
    biquad_value: int = 0
    main_send: int = FULL_VOLUME
    surround_pan: int = 0
    surround_mode: int = 0


def stereo_pairs(channel_count: int) -> list[StreamTrack]:
    pairs = channels.stereo_pairs(channel_count)
    return [StreamTrack(tuple(pair)) for pair in pairs]


@dataclass(slots=True)
class Stream:
    audio: Audio
    tracks: list[StreamTrack]


@dataclass(frozen=True, slots=True)
class StreamTiming:
    sample_rate: int
    sample_count: int
    loop: tuple[int, int] | None


@dataclass(frozen=True, slots=True)
class StreamLayout:
    family: Family
    platform: Platform
    channel_count: int
    tracks: list[StreamTrack] | None
