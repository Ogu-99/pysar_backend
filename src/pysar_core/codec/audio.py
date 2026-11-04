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
            raise ValueError("Audio needs at least one channel.")

        if self.sample_rate <= 0:
            raise ValueError(f"The audio sample rate must be positive, not {self.sample_rate}.")

        if any(channel.typecode != "h" for channel in self.channels):
            raise ValueError("Audio channels must hold signed 16-bit samples.")

        if any(len(channel) != self.sample_count for channel in self.channels):
            raise ValueError("All audio channels need the same number of samples.")

        check_loop(self.loop, self.sample_count)


def check_writable(audio: Audio, kind: str) -> None:
    audio.check()
    if not audio.sample_count:
        raise WriteError(f"A {kind} needs at least one sample.")

    if audio.loop is not None and audio.loop[1] != audio.sample_count:
        raise UnsupportedError(
            f"{kind.capitalize()} loops must end at the last sample. Trim the audio to the loop end before writing it.")


def check_loop(loop: tuple[int, int] | None, count: int) -> None:
    if loop is not None:
        start, end = loop
        if not 0 <= start < end <= count:
            raise ValueError(f"Loop {start} to {end} is outside the audio's {count} samples.")


def loop_to_end(start: int, count: int) -> tuple[int, int] | None:
    if count <= 0:
        return None

    return min(start, count - 1), count
