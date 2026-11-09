"""Represent planar PCM audio with optional loop points.

Audio stores mutable signed 16-bit channels and a sample rate in Hz. Loop bounds are sample indices with an exclusive
end. Validation is explicit through Audio.check(). audio_changes() tells what an encoder changed to fit a platform.
"""

from array import array
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pysar_core.errors import UnsupportedError, WriteError

if TYPE_CHECKING:
    SampleArray = array[int]
    FloatArray = array[float]
else:
    SampleArray = array
    FloatArray = array


@dataclass(slots=True)
class Audio:
    """Hold borrowed channel arrays and loop bounds without validating them at construction.

    channels remain mutable. Call check() before passing untrusted audio into an encoder or renderer.
    """

    channels: list[SampleArray]
    sample_rate: int
    loop: tuple[int, int] | None = None

    @property
    def sample_count(self) -> int:
        return len(self.channels[0]) if self.channels else 0

    @property
    def channel_count(self) -> int:
        return len(self.channels)

    def check(self) -> None:
        if not self.channels:
            raise ValueError("audio requires at least one channel, got 0")

        if self.sample_rate <= 0:
            raise ValueError(f"sample_rate must be positive, got {self.sample_rate!r}")

        for index, channel in enumerate(self.channels):
            if channel.typecode != "h":
                raise ValueError(f"channel {index} requires array typecode 'h', got {channel.typecode!r}")
            if len(channel) != self.sample_count:
                raise ValueError(f"channel {index} has {len(channel)} samples, expected {self.sample_count}")

        check_loop(self.loop, self.sample_count)


def check_writable(audio: Audio, kind: str) -> None:
    audio.check()
    if not audio.sample_count:
        raise WriteError(f"{kind} requires at least one sample, got 0")

    if audio.loop is not None and audio.loop[1] != audio.sample_count:
        raise UnsupportedError(f"{kind} loop ends at {audio.loop[1]!r}, expected sample count {audio.sample_count}")


def check_loop(loop: tuple[int, int] | None, count: int) -> None:
    if loop is not None:
        start, end = loop
        if not 0 <= start < end <= count:
            raise ValueError(f"loop {loop!r} must satisfy 0 <= start < end <= {count}")


def loop_to_end(start: int, count: int) -> tuple[int, int] | None:
    if count <= 0:
        return None

    return min(start, count - 1), count


@dataclass(frozen=True, slots=True)
class AudioChanges:
    """What storing audio for a platform changed about it. False when it was stored as given.

    sample_rate is the rate before and after in Hz, None if it was kept. DS waves change rates to fit hardware timers
    and to make loops whole words.
    """

    mixed_down: bool = False
    sample_rate: tuple[int, int] | None = None

    def __bool__(self) -> bool:
        return self.mixed_down or self.sample_rate is not None


def audio_changes(audio: Audio, channel_count: int, sample_rate: int) -> AudioChanges:
    """Compare audio with the channel count and rate in Hz it was stored with."""
    rate = None if sample_rate == audio.sample_rate else (audio.sample_rate, sample_rate)
    return AudioChanges(channel_count < audio.channel_count, rate)
