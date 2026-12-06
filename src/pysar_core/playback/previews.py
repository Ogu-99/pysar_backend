"""Render seekable audio previews in background threads.

preview() creates a playback cursor over rendered audio. PreviewCache shares audio for matching archive states and
playback settings. Active cursors retain their audio after cache eviction.

PreviewCache belongs to the editor thread. Preview supports one audio reader with concurrent seek and stop calls.
"""

import math
import threading
import weakref
from array import array
from collections import OrderedDict
from collections.abc import Callable, Collection, Hashable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from pysar_core.codec.audio import Audio, SampleArray
from pysar_core.errors import PysarCoreError
from pysar_core.filesystem import StrPath
from pysar_core.model import SoundArchive, sources
from pysar_core.model.external_files import ExternalFiles
from pysar_core.model.history import History
from pysar_core.model.items import Sound
from pysar_core.opening import Source
from pysar_core.playback.options import Variation
from pysar_core.playback.renderers import source_renderer
from pysar_core.rendering import CHANNELS, Renderer, Rendering, SequenceRenderer
from pysar_core.rendering.audio import DEFAULT_MAX_SECONDS, DEFAULT_TAIL_SECONDS

AHEAD_SECONDS = 5.0

PRERENDER_SECONDS = 10.0

DEFAULT_CACHE_BYTES = 256 * 1024 * 1024

MAX_CACHED_SOUNDS = 16

SAMPLE_BYTES = array("h").itemsize


class RenderedSound:
    """Render interleaved stereo PCM on demand in a background thread.

    The audio buffer grows from the start. Releasing the last reference cancels further rendering.
    """

    def __init__(
        self,
        renderer: Renderer,
        *,
        max_seconds: float = DEFAULT_MAX_SECONDS,
        tail_seconds: float = DEFAULT_TAIL_SECONDS,
    ) -> None:

        for name, seconds in (("max_seconds", max_seconds), ("tail_seconds", tail_seconds)):
            if not math.isfinite(seconds) or seconds < 0:
                raise ValueError(f"{name} must be finite and nonnegative, got {seconds!r}")

        # Load before starting the worker to avoid reading archive state during an editor mutation.
        renderer.load()
        if isinstance(renderer, SequenceRenderer):
            renderer.follow_keys()

        self.sample_rate = renderer.system.output_rate

        seconds = max_seconds + tail_seconds
        self.max_length = renderer.system.frames_in(seconds) * renderer.system.frame_samples
        rendering = Rendering(renderer, loops=None, max_seconds=max_seconds, tail_seconds=tail_seconds)
        self._thread = _RenderThread(rendering)
        weakref.finalize(self, self._thread.cancel)

    @property
    def length(self) -> int:
        """Frames rendered so far. Each frame contains one sample per channel."""
        return len(self._thread.samples) // CHANNELS

    @property
    def complete(self) -> bool:
        return self._thread.complete

    @property
    def size(self) -> int:
        """Number of bytes currently held in the PCM buffer."""
        return len(self._thread.samples) * SAMPLE_BYTES

    def want(self, length: int) -> None:
        """Request rendering through length frames from the start."""
        self._thread.want(length)

    def keys_at(self, place: int) -> dict[int, list[int]]:
        """Return sounding MIDI keys grouped by sequence track.

        Args:
            place: Frame offset from the start. Only rendered note changes are available.
        """
        with self._thread.changed:
            changes = list(self._thread.keys)

        pressed: dict[tuple[int, int], int] = {}
        for at, track, key, down in changes:
            if at > place:
                break

            count = pressed.get((track, key), 0) + (1 if down else -1)
            pressed[track, key] = count

        keys: dict[int, list[int]] = {}
        for (track, key), count in sorted(pressed.items()):
            if count > 0:
                keys.setdefault(track, []).append(key)

        return keys

    def samples(self, start: int, count: int, *, stop_waiting: Callable[[], bool] | None = None) -> SampleArray:
        """Wait for frames starting at start and return interleaved PCM.

        Rendering exceptions propagate to the caller.

        Args:
            count: Maximum number of frames to read.
            stop_waiting: Cancel the wait when this returns True. Call wake() after changing its state.

        Returns:
            Signed 16-bit samples. The result can be short at the end or after cancellation.
        """
        _check_sample_range(start, count)
        if count == 0:
            return array("h")

        end = start + count
        self._want_ahead_of(end)
        return self._thread.samples_until(start, end, stop_waiting)

    def samples_now(self, start: int, count: int) -> tuple[SampleArray, bool]:
        """Read available frames without waiting.

        Rendering exceptions propagate to the caller.

        Returns:
            Interleaved PCM and a flag indicating whether more frames can arrive.
        """
        _check_sample_range(start, count)
        end = start + count
        self._want_ahead_of(end)
        return self._thread.samples_now(start, end)

    def wake(self) -> None:
        """Wake blocked readers to check their cancellation callback."""
        self._thread.wake()

    def cancel(self) -> None:
        """Stop background rendering. Already rendered audio remains available."""
        self._thread.cancel()

    def _want_ahead_of(self, end: int) -> None:
        self.want(end + round(AHEAD_SECONDS * self.sample_rate))


class _RenderThread:
    """Own the worker state without retaining the public RenderedSound object."""

    def __init__(self, rendering: Rendering) -> None:
        # None once rendering is over. The renderer holds a copy of every wave
        # it played, which for a stream is the whole decoded stream.
        self.rendering: Rendering | None = rendering
        self.samples = array("h")

        self.keys: list[tuple[int, int, int, bool]] = []

        self.wanted = 0
        self.complete = False
        self.cancelled = False

        self.stopped = False
        self.error: Exception | None = None
        self.changed = threading.Condition()
        self.thread: threading.Thread | None = None

    def want(self, length: int) -> None:
        with self.changed:
            if self.stopped:
                return

            if length > self.wanted:
                self.wanted = length
                self.changed.notify_all()

            if self.thread is None:
                self.thread = threading.Thread(target=self._render, daemon=True)
                try:
                    self.thread.start()
                except RuntimeError as error:
                    self.thread = None
                    self.error = error
                    self._end()
                    self.changed.notify_all()
                    raise

    def samples_until(self, start: int, end: int, stop_waiting: Callable[[], bool] | None) -> SampleArray:
        with self.changed:
            while len(self.samples) < end * CHANNELS and not self.stopped:
                if stop_waiting is not None and stop_waiting():
                    break

                self.changed.wait()

            if self.error is not None:
                raise self.error

            return self.samples[start * CHANNELS : end * CHANNELS]

    def samples_now(self, start: int, end: int) -> tuple[SampleArray, bool]:
        with self.changed:
            if self.error is not None:
                raise self.error

            return self.samples[start * CHANNELS : end * CHANNELS], not self.stopped

    def wake(self) -> None:
        with self.changed:
            self.changed.notify_all()

    def cancel(self) -> None:
        with self.changed:
            self.cancelled = True
            if self.thread is None:
                self._end()
            self.changed.notify_all()

    def _end(self) -> None:
        # Hold the lock. Rendered audio stays available to readers.
        if self.rendering is not None:
            self.rendering.close()
            self.rendering = None

        self.stopped = True

    def _render(self) -> None:
        rendering = self.rendering
        assert rendering is not None
        pieces = iter(rendering)
        try:
            while self._wait_until_wanted():
                piece = next(pieces, None)
                with self.changed:
                    if piece is None:
                        self.complete = True
                        break

                    self.samples += piece
                    self._take_keys(rendering)
                    self.changed.notify_all()
        except Exception as error:
            self.error = error
        finally:
            with self.changed:
                self._end()
                self.changed.notify_all()

    def _take_keys(self, rendering: Rendering) -> None:
        renderer = rendering.renderer
        if not isinstance(renderer, SequenceRenderer) or not renderer.key_changes:
            return

        for change in renderer.key_changes:
            at = rendering.samples_at(change.frame)
            self.keys.append((at, change.track, change.key, change.down))

        renderer.key_changes.clear()

    def _wait_until_wanted(self) -> bool:
        with self.changed:
            while len(self.samples) >= self.wanted * CHANNELS and not self.cancelled:
                self.changed.wait()

            return not self.cancelled


class Preview:
    """Keep a seekable cursor over shared rendered audio."""

    channels = CHANNELS

    def __init__(self, rendered: RenderedSound) -> None:
        self.sample_rate = rendered.sample_rate
        self._rendered = rendered

        self._sample_position = 0
        self._position_lock = threading.Lock()
        self._cursor_revision = 0
        self._stopped = False

    @property
    def position(self) -> float:
        """Position of the next read in seconds."""
        return self._sample_position / self.sample_rate

    @property
    def keys(self) -> dict[int, list[int]]:
        """Sounding MIDI keys at the cursor grouped by sequence track."""
        return self._rendered.keys_at(self._sample_position)

    @property
    def length(self) -> float | None:
        """Total duration in seconds. None until rendering reaches the end."""
        if not self._rendered.complete:
            return None

        return self._rendered.length / self.sample_rate

    @property
    def rendered_seconds(self) -> float:
        """Duration of the audio rendered so far in seconds."""
        return self._rendered.length / self.sample_rate

    @property
    def finished(self) -> bool:
        if self._stopped:
            return True

        rendered = self._rendered
        return rendered.complete and self._sample_position >= rendered.length

    def seek(self, seconds: float) -> None:
        """Move the cursor in seconds and resume a stopped preview.

        Negative positions clamp to the start.
        """
        if not math.isfinite(seconds):
            raise ValueError(f"seek position must be finite, got {seconds!r}")

        with self._position_lock:
            self._sample_position = max(0, round(seconds * self.sample_rate))
            self._cursor_revision += 1
            self._stopped = False

        self._rendered.wake()

    def read(self, count: int) -> SampleArray:
        """Read count frames of interleaved signed 16-bit PCM.

        Wait for rendering when needed. End-of-stream and stop() can produce a short result.
        """
        _check_sample_range(0, count)
        while True:
            with self._position_lock:
                if self._stopped:
                    return array("h")
                start, revision = self._sample_position, self._cursor_revision

            def stopped_or_moved(revision: int = revision) -> bool:
                return self._stopped or self._cursor_revision != revision

            samples = self._rendered.samples(start, count, stop_waiting=stopped_or_moved)
            with self._position_lock:
                if self._stopped:
                    return array("h")
                if self._cursor_revision != revision:
                    continue

                self._sample_position += len(samples) // CHANNELS
                return samples

    def read_now(self, count: int) -> SampleArray:
        """Read count frames without waiting for rendering.

        Unrendered frames return as silence without advancing the cursor. Only the end produces a short result.
        """
        _check_sample_range(0, count)
        with self._position_lock:
            if self._stopped:
                return array("h")

            samples, more = self._rendered.samples_now(self._sample_position, count)
            self._sample_position += len(samples) // CHANNELS

        missing = count * CHANNELS - len(samples)
        if more and missing:
            samples += array("h", bytes(missing * SAMPLE_BYTES))

        return samples

    def read_to_end(self) -> Audio:
        """Read the remaining audio up to the rendering limit."""
        rest = self.read(max(0, self._rendered.max_length - self._sample_position))
        channels = [rest[channel::CHANNELS] for channel in range(CHANNELS)]
        return Audio(channels, self.sample_rate)

    def stop(self) -> None:
        """Interrupt reads until seek() resumes playback."""
        with self._position_lock:
            self._stopped = True
            self._cursor_revision += 1
        self._rendered.wake()


def preview(
    source: Source | Audio,
    name: Sound | str | int | None = None,
    *,
    max_seconds: float = DEFAULT_MAX_SECONDS,
    directory: ExternalFiles | StrPath | None = None,
    tracks: Collection[int] | None = None,
    variation: Variation | None = None,
) -> Preview:
    """Create a preview using the same source selection as render().

    Args:
        max_seconds: Stop an otherwise endless sound after this many seconds.
    """
    renderer = source_renderer(source, name, directory=directory, tracks=tracks, variation=variation)
    return Preview(RenderedSound(renderer, max_seconds=max_seconds))


@dataclass(frozen=True, slots=True)
class _PreviewOptions:
    tracks: Collection[int] | None = None
    variation: Variation | None = None

    def key(self) -> Hashable:
        picked = None if self.tracks is None else frozenset(self.tracks)
        variation = None if self.variation is None else self.variation.key()
        return picked, variation


class PreviewCache:
    """Share rendered audio between previews of unchanged archive sounds.

    Eviction keeps the most recent sound even if it exceeds max_bytes. Background rendering can temporarily exceed the
    limit between cache requests. This cache is owned by one editor thread.
    """

    def __init__(self, max_bytes: int = DEFAULT_CACHE_BYTES) -> None:
        if max_bytes < 0:
            raise ValueError(f"cache size must be nonnegative, got {max_bytes!r}")

        self.max_bytes = max_bytes

        self._archives = weakref.WeakKeyDictionary[SoundArchive, _ArchiveSounds]()

        self._used: OrderedDict[int, RenderedSound] = OrderedDict()

    def preview(
        self,
        archive: SoundArchive,
        sound: Sound | str | int,
        *,
        directory: ExternalFiles | StrPath | None = None,
        tracks: Collection[int] | None = None,
        variation: Variation | None = None,
    ) -> Preview:
        """Create a cursor and reuse audio for matching source and playback settings."""
        options = _PreviewOptions(tracks, variation)
        return Preview(self._rendered(archive, sound, directory, options))

    def prerender(
        self,
        archive: SoundArchive,
        sounds: Iterable[Sound | str | int],
        *,
        directory: ExternalFiles | StrPath | None = None,
    ) -> None:
        """Start rendering sound beginnings for later playback.

        Unplayable sounds are skipped. Requesting their preview directly still raises the original error.
        """
        for sound in sounds:
            try:
                rendered = self._rendered(archive, sound, directory, _PreviewOptions())
            except PysarCoreError:
                continue

            rendered.want(round(PRERENDER_SECONDS * rendered.sample_rate))

    def forget(self, archive: SoundArchive) -> None:
        """Drop cached audio for an archive. Existing previews retain their own references."""
        known = self._archives.pop(archive, None)
        if known is not None:
            self._forget(known.sounds.values())

    def clear(self) -> None:
        """Drop cached audio for every archive. Existing previews can continue playing."""
        self._forget(list(self._used.values()))
        self._archives.clear()

    def _rendered(
        self,
        archive: SoundArchive,
        sound: Sound | str | int,
        file_search: ExternalFiles | StrPath | None,
        options: _PreviewOptions,
    ) -> RenderedSound:
        found = sources.find_sound(archive, sound)
        history = archive.history
        # Pending edits keep the committed revision. They must not read or replace its cached audio.
        known = None if history.editing else self._archives.get(archive)
        if known is None or not known.describes(history):
            if known is not None:
                self._forget(known.sounds.values())

            known = _ArchiveSounds(weakref.ref(history), history.revision)
            if not history.editing:
                self._archives[archive] = known

        key = (id(found), _directory_key(file_search), options.key())
        rendered = known.sounds.get(key)
        if rendered is None:
            renderer = source_renderer(
                archive, found, directory=file_search, tracks=options.tracks, variation=options.variation
            )
            rendered = known.sounds[key] = RenderedSound(renderer)

        if history.editing:
            return rendered

        self._used[id(rendered)] = rendered
        self._used.move_to_end(id(rendered))
        self._keep_within_size()
        return rendered

    def _keep_within_size(self) -> None:
        total = sum(rendered.size for rendered in self._used.values())
        for rendered in list(self._used.values())[:-1]:
            if total <= self.max_bytes and len(self._used) <= MAX_CACHED_SOUNDS:
                return

            total -= rendered.size
            self._forget([rendered])
            for known in self._archives.values():
                sounds = known.sounds
                for key in [key for key, each in sounds.items() if each is rendered]:
                    del sounds[key]

    def _forget(self, rendered_sounds: Iterable[RenderedSound]) -> None:
        for rendered in list(rendered_sounds):
            self._used.pop(id(rendered), None)


@dataclass(slots=True)
class _ArchiveSounds:
    # An edit of the archive's own settings keeps the archive in its history.
    # Keep this reference weak so the cache cannot keep the archive alive.
    history: "weakref.ref[History]"
    revision: int

    sounds: dict[Hashable, RenderedSound] = field(default_factory=dict)

    def describes(self, history: History) -> bool:
        return self.history() is history and self.revision == history.revision


def _directory_key(directory: ExternalFiles | StrPath | None) -> Hashable:
    if isinstance(directory, ExternalFiles):
        picked = sorted((stored, str(path.resolve())) for stored, path in directory.picked.items())
        return tuple(str(folder.resolve()) for folder in directory.folders), tuple(picked)

    return None if directory is None else str(Path(directory).resolve())


def _check_sample_range(start: int, count: int) -> None:
    if start < 0:
        raise ValueError(f"sample start must be nonnegative, got {start!r}")
    if count < 0:
        raise ValueError(f"sample count must be nonnegative, got {count!r}")
