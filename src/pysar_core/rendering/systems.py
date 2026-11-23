"""Describe console playback clocks and voice behavior.

SOUND_SYSTEMS provides family defaults. SoundSystem.best_at() chooses a frame size for a requested sample rate while
preserving the update interval as closely as possible.
"""

import math
import struct
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Self

from pysar_core.formats.jaudio import strm
from pysar_core.formats.nw import stm
from pysar_core.formats.nw4r import rstm
from pysar_core.platform import Family, Platform

CTR_SAMPLE_RATE = 268_111_856 / 8192
NITRO_FRAME_SECONDS = 64 * 2728 / 33_513_982
NITRO_FRAME_SAMPLES = 170
MILLISECONDS_PER_SECOND = 1000
MAX_FRAME_SAMPLES = 512


@dataclass(frozen=True, slots=True)
class SoundSystem:
    name: str
    sample_rate: float
    frame_samples: int
    update_milliseconds: int
    voices: int

    ramps_envelope: bool
    stops_when_envelope_silent: bool
    smooth_lfo: bool
    filters_follow_pitch: bool
    biquad_needs_value: bool
    ties_keep_instrument_volume: bool
    known_resampling_filters: bool
    stream_tracks: int
    sinc_resampling: bool = False
    jaudio2_voices: bool = False
    jaudio1_voices: bool = False
    input_gain: float = 1.0
    output_gain: float = 1.0
    oscillator_stop_release: int = 0
    updates_voices_first: bool = False
    tracks: int = 16

    @property
    def jaudio_voices(self) -> bool:
        """Return whether this system uses a JAudio voice implementation."""
        return self.jaudio1_voices or self.jaudio2_voices

    @property
    def output_rate(self) -> int:
        return round(self.sample_rate)

    @property
    def frame_seconds(self) -> float:
        return self.frame_samples / self.sample_rate

    @property
    def envelope_seconds(self) -> float:
        if self.jaudio_voices:
            return 1.0

        milliseconds = self.frame_samples * MILLISECONDS_PER_SECOND
        return milliseconds / (self.sample_rate * self.update_milliseconds)

    def frames_in(self, seconds: float) -> int:
        return round(seconds / self.frame_seconds)

    def best_at(self, sample_rate: float) -> Self:
        if not math.isfinite(sample_rate) or sample_rate <= 0:
            raise ValueError(f"rendering sample_rate must be finite and positive, got {sample_rate!r}")

        frame_samples = round(self.frame_seconds * sample_rate)
        if not 1 <= frame_samples <= MAX_FRAME_SAMPLES:
            raise ValueError(
                f"rate {sample_rate!r} Hz needs {frame_samples} samples per frame, expected 1-{MAX_FRAME_SAMPLES}"
            )

        return replace(self, sample_rate=sample_rate, frame_samples=frame_samples, sinc_resampling=True)


NITRO = SoundSystem(
    name="DS",
    sample_rate=NITRO_FRAME_SAMPLES / NITRO_FRAME_SECONDS,
    frame_samples=NITRO_FRAME_SAMPLES,
    update_milliseconds=5,
    voices=16,
    ramps_envelope=False,
    stops_when_envelope_silent=True,
    smooth_lfo=False,
    filters_follow_pitch=False,
    biquad_needs_value=False,
    ties_keep_instrument_volume=False,
    known_resampling_filters=False,
    stream_tracks=1,
)
WII = SoundSystem(
    name="Wii",
    sample_rate=32000.0,
    frame_samples=96,
    update_milliseconds=3,
    voices=96,
    ramps_envelope=True,
    stops_when_envelope_silent=False,
    smooth_lfo=False,
    filters_follow_pitch=False,
    biquad_needs_value=False,
    ties_keep_instrument_volume=False,
    known_resampling_filters=False,
    stream_tracks=rstm.MAX_TRACKS,
)
CTR = SoundSystem(
    name="3DS",
    sample_rate=CTR_SAMPLE_RATE,
    frame_samples=160,
    update_milliseconds=5,
    voices=24,
    ramps_envelope=False,
    stops_when_envelope_silent=True,
    smooth_lfo=True,
    filters_follow_pitch=True,
    biquad_needs_value=True,
    ties_keep_instrument_volume=True,
    known_resampling_filters=False,
    stream_tracks=stm.PLAYED_TRACKS[Platform.THREE_DS],
)

CAFE = SoundSystem(
    name="Wii U",
    sample_rate=32000.0,
    frame_samples=96,
    update_milliseconds=3,
    voices=96,
    ramps_envelope=False,
    stops_when_envelope_silent=True,
    smooth_lfo=True,
    filters_follow_pitch=True,
    biquad_needs_value=True,
    ties_keep_instrument_volume=True,
    known_resampling_filters=True,
    stream_tracks=stm.PLAYED_TRACKS[Platform.WII_U],
)


def _single(value: float) -> float:
    single: float = struct.unpack("<f", struct.pack("<f", value))[0]
    return single


JAUDIO2_SAMPLE_RATE = _single(32000 * _single(1.0008897))
JAUDIO2 = SoundSystem(
    name="Wii JAudio2",
    sample_rate=JAUDIO2_SAMPLE_RATE,
    frame_samples=80,
    update_milliseconds=2,
    voices=64,
    ramps_envelope=False,
    stops_when_envelope_silent=True,
    smooth_lfo=False,
    filters_follow_pitch=False,
    biquad_needs_value=False,
    ties_keep_instrument_volume=True,
    known_resampling_filters=True,
    stream_tracks=strm.CHANNEL_MAX // 2,
    jaudio2_voices=True,
    output_gain=0.9,
    updates_voices_first=True,
    tracks=256,
)


JAUDIO1_SAMPLE_RATE = 32028.5
JAUDIO1 = replace(
    JAUDIO2,
    name="GameCube JAudio1",
    sample_rate=JAUDIO1_SAMPLE_RATE,
    stream_tracks=1,
    jaudio1_voices=True,
    jaudio2_voices=False,
    input_gain=0.5,
    output_gain=1.2,
    updates_voices_first=False,
)

# nn::atk mixes at 48 kHz. The rest is the Wii U's, which no Switch game has been checked against.
SWITCH = replace(CAFE, name="Switch", sample_rate=48000.0, frame_samples=144)

SOUND_SYSTEMS: Mapping[Family, SoundSystem] = {
    Family.ALTO: replace(CAFE, name="Alto recordings", sample_rate=48000),
    Family.NITRO: NITRO,
    Family.NW4R: WII,
    Family.CTR: CTR,
    Family.CAFE: CAFE,
    Family.JAUDIO1: JAUDIO1,
    Family.JAUDIO2: JAUDIO2,
}
