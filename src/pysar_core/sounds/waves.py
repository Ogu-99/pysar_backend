"""Read wave collections lazily and cache decoded samples.

FileWaves keeps parsed records beside their source buffers. DecodedCache shares a memory budget across collections.
Callers must leave borrowed buffers and cached Audio unchanged.
"""

import threading
import weakref
from collections import OrderedDict, deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Generic, Protocol, TypeVar

from pysar_core.binary import Buffer
from pysar_core.codec.audio import Audio

DSP_ADPCM = 2
DECODED_BYTES = 64_000_000
_decoded_lock = threading.Lock()
_decoded: "OrderedDict[tuple[weakref.ref[DecodedCache], int], tuple[Audio, int]]" = OrderedDict()
_decoded_bytes = 0
# Caches that are gone while their audio is still in _decoded.
_released: "deque[weakref.ref[DecodedCache]]" = deque()


class DecodedCache:
    def __init__(self) -> None:
        self._ref = weakref.ref(self, _forget_decoded)

    def get(self, index: int) -> Audio | None:
        key = (self._ref, index)
        with _decoded_lock:
            _drop_released()
            found = _decoded.get(key)
            if found is not None:
                _decoded.move_to_end(key)
                return found[0]
        return None

    def __setitem__(self, index: int, audio: Audio) -> None:
        global _decoded_bytes
        size = sum(len(channel) * channel.itemsize for channel in audio.channels)
        key = (self._ref, index)
        with _decoded_lock:
            _drop_released()
            before = _decoded.pop(key, None)
            if before is not None:
                _decoded_bytes -= before[1]
            if size > DECODED_BYTES:
                return
            _decoded[key] = (audio, size)
            _decoded_bytes += size
            while _decoded_bytes > DECODED_BYTES:
                _, (_, dropped) = _decoded.popitem(last=False)
                _decoded_bytes -= dropped


def _forget_decoded(owner: "weakref.ref[DecodedCache]") -> None:
    # The garbage collector can free a cache on a thread that is inside the
    # lock. Waiting for the lock here would then never end. Whoever takes the
    # lock next drops the audio instead.
    _released.append(owner)
    if _decoded_lock.acquire(blocking=False):
        try:
            _drop_released()
        finally:
            _decoded_lock.release()


def _drop_released() -> None:
    """Drop the audio of every cache that is gone. The caller holds the lock."""
    global _decoded_bytes
    while _released:
        owner = _released.popleft()
        for key in [key for key in _decoded if key[0] is owner]:
            _, size = _decoded.pop(key)
            _decoded_bytes -= size


@dataclass(frozen=True, slots=True)
class WaveSummary:
    """Describe a wave's audio from its header, without decoding it.

    sample_count is the number of samples that play, the same as its decoded
    Audio has. loop_start is the first sample of the loop. None means the
    wave plays once. A loop ends at sample_count.
    """

    sample_rate: int
    sample_count: int
    channel_count: int
    loop_start: int | None = field(default=None, kw_only=True)

    @property
    def loops(self) -> bool:
        return self.loop_start is not None


class Waves(Protocol):
    def __len__(self) -> int: ...

    def summary(self, index: int) -> WaveSummary: ...

    def audio(self, index: int) -> Audio: ...


class WaveReference(Protocol):
    wave_index: int


def check_loop(start: int, end: int, stored: int) -> None:
    if not 0 <= start < end <= stored:
        raise ValueError(f"loop {(start, end)!r} must satisfy 0 <= start < end <= {stored}")


ParsedWave = TypeVar("ParsedWave")


class FileWaves(Generic[ParsedWave]):
    def __init__(
        self,
        files: Sequence[Buffer],
        read: Callable[[Buffer], ParsedWave],
        decode: Callable[[ParsedWave], Audio],
        describe: Callable[[ParsedWave], WaveSummary],
    ) -> None:
        self._files = files
        self._read = read
        self._decode = decode
        self._describe = describe
        self._parsed: dict[int, ParsedWave] = {}
        self._decoded = DecodedCache()

    def __len__(self) -> int:
        return len(self._files)

    def summary(self, index: int) -> WaveSummary:
        return self._describe(self._parsed_wave(index))

    def audio(self, index: int) -> Audio:
        audio = self._decoded.get(index)
        if audio is None:
            audio = self._decode(self._parsed_wave(index))
            self._decoded[index] = audio

        return audio

    def _parsed_wave(self, index: int) -> ParsedWave:
        wave = self._parsed.get(index)
        if wave is None:
            wave = self._read(self._files[index])
            self._parsed[index] = wave

        return wave


class DecodedWaves:
    def __init__(self, waves: Sequence[Audio]) -> None:
        self._waves = waves

    def __len__(self) -> int:
        return len(self._waves)

    def summary(self, index: int) -> WaveSummary:
        audio = self._waves[index]
        loop_start = None if audio.loop is None else audio.loop[0]
        channels = audio.channel_count
        return WaveSummary(audio.sample_rate, audio.sample_count, channels, loop_start=loop_start)

    def audio(self, index: int) -> Audio:
        return self._waves[index]
