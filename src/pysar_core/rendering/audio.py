"""Read rendered audio with loop limits and release tails.

Rendering yields float32 stereo chunks from one renderer. Playback exposes signed 16-bit sample reads. Both consume one
shared playback position and are intended for a single reader.
"""

import math
from array import array
from collections.abc import Generator, Iterator

from pysar_core.codec.audio import Audio, FloatArray, SampleArray
from pysar_core.rendering.engine import CHANNELS, Renderer, to_pcm16

DEFAULT_MAX_SECONDS = 600.0
DEFAULT_TAIL_SECONDS = 10.0

PIECE_FRAMES = 256
MOST_PASSES = 2**40


class Rendering:
    def __init__(
        self,
        renderer: Renderer,
        *,
        loops: int | None = 0,
        max_seconds: float | None = DEFAULT_MAX_SECONDS,
        tail_seconds: float = DEFAULT_TAIL_SECONDS,
        unhurried: bool = False,
    ) -> None:
        """Read a renderer's audio piece by piece.

        Args:
            unhurried: Let the renderer take the time it needs to look ahead
                (Renderer.take_time()). Pass True when the audio goes to a
                file. A live preview leaves it False.
        """
        if unhurried:
            renderer.take_time()

        self.renderer = renderer
        self.loops = loops
        self.max_seconds = max_seconds
        self.tail_seconds = tail_seconds
        self.piece_frames = PIECE_FRAMES
        self.loop: tuple[int, int] | None = None
        self.repeated: tuple[int, int] | None = None
        self._first_frame = renderer.frame
        self._passes = 0
        self._passes_before_sounding = 0
        self._rendered = self._render()

    def __iter__(self) -> Iterator[SampleArray]:
        return map(to_pcm16, self._rendered)

    def floats(self) -> Iterator[FloatArray]:
        return map(_floats, self._rendered)

    def raw(self) -> Iterator[bytes]:
        return self._rendered

    def close(self) -> None:
        self._rendered.close()

    def stop(self) -> None:
        self.renderer.stop()

    def _render(self) -> Generator[bytes, None, None]:
        renderer = self.renderer
        system = renderer.system
        last_frame = None
        if self.max_seconds is not None:
            last_frame = renderer.frame + system.frames_in(self.max_seconds)

        loop_pass = yield from renderer.play(lambda: self.loops, last_frame)
        if loop_pass is not None:
            self.repeated = (self.samples_at(loop_pass.start), self.samples_at(loop_pass.end))
            if loop_pass.exact:
                self.loop = self.repeated

        if not renderer.stopped:
            self._passes_before_sounding = self._passes_before(renderer.frame)
            sounding_end = self._sounding_end(last_frame)
            while not renderer.finished and not renderer.stopped:
                sounding_end = self._sounding_end(last_frame)
                frames = self.piece_frames
                if sounding_end is not None:
                    frames = min(frames, sounding_end - renderer.frame)

                if frames <= 0:
                    break

                pass_end = self._next_pass_end() if self.loops is None else None
                if pass_end is not None:
                    frames = min(frames, pass_end - renderer.frame)

                yield renderer.render(frames)

            # Notes with a finite fade should finish instead of repeating.
            if renderer.finished or renderer.frame != sounding_end:
                self.repeated = None

            if not renderer.stopped:
                renderer.stop()

        tail_end = renderer.frame + system.frames_in(self.tail_seconds)
        yield from self._render_while_sounding(tail_end)

    def _sounding_end(self, last_frame: int | None) -> int | None:
        # The last pass must include notes held across the loop boundary.
        renderer = self.renderer
        loops = self.loops
        if loops:
            loops = max(loops, self._passes_before_sounding + 1)

        loop_end = None if loops is None else renderer.loop_end(loops)
        ends = [end for end in (last_frame, loop_end) if end is not None]
        sounding_end = min(ends, default=None)
        previous = renderer.loop_end(loops - 1) if loops else None
        if loop_end == sounding_end and loop_end is not None and previous is not None:
            end = self.samples_at(loop_end)
            start = self.samples_at(previous)
            length = renderer.loop_samples(loops) if loops else None
            if length:
                start = max(end - length, 0)

            self.repeated = start, end

        return sounding_end

    def _passes_before(self, frame: int) -> int:
        # Exponential search bounds the work even when the requested loop count is large.
        renderer = self.renderer

        def before(passes: int) -> bool:
            end = renderer.loop_end(passes)
            return end is not None and end < frame

        if not before(0):
            return 0

        ended, after = 0, 1
        while before(after) and after < MOST_PASSES:
            ended, after = after, after * 2

        while after - ended > 1:
            middle = (ended + after) // 2
            if before(middle):
                ended = middle
            else:
                after = middle

        return after

    @property
    def stopped_at(self) -> int | None:
        frame = self.renderer.stopped_frame
        return None if frame is None else self.samples_at(frame)

    def _next_pass_end(self) -> int | None:
        renderer = self.renderer
        while True:
            end = renderer.loop_end(self._passes)
            if end is None or end > renderer.frame:
                return end

            self._passes += 1

    def samples_at(self, frame: int) -> int:
        return (frame - self._first_frame) * self.renderer.system.frame_samples

    def _render_while_sounding(self, last_frame: int | None) -> Iterator[bytes]:
        renderer = self.renderer
        while not renderer.finished:
            frames = self.piece_frames
            if last_frame is not None:
                frames = min(frames, last_frame - renderer.frame)

            if frames <= 0:
                return

            yield renderer.render(frames)


def _floats(piece: bytes) -> FloatArray:
    floats = array("f")
    floats.frombytes(piece)
    return floats


def render_to_end(
    renderer: Renderer,
    *,
    loops: int | None = 0,
    max_seconds: float = DEFAULT_MAX_SECONDS,
    tail_seconds: float = DEFAULT_TAIL_SECONDS,
) -> Audio:
    renderer.take_time()
    playback = Playback(renderer, loops=loops, max_seconds=max_seconds, tail_seconds=tail_seconds)
    return playback.read_to_end()


class Playback:
    """Read stereo samples from one rendering position.

    Read counts are frames per channel. stop() releases voices and leaves their tails available to the reader.
    """

    channels = CHANNELS

    def __init__(
        self,
        renderer: Renderer,
        *,
        loops: int | None = None,
        max_seconds: float | None = None,
        tail_seconds: float = DEFAULT_TAIL_SECONDS,
    ) -> None:
        self._rendering = Rendering(renderer, loops=loops, max_seconds=max_seconds, tail_seconds=tail_seconds)
        self.sample_rate = renderer.system.output_rate
        self._frame_samples = renderer.system.frame_samples
        self._pieces = iter(self._rendering)
        self._buffer = array("h")
        self._over = False
        self._started = False
        self._stop_asked = False

    @property
    def finished(self) -> bool:
        return self._over and not self._buffer

    def read(self, count: int) -> SampleArray:
        if count < 0:
            raise ValueError(f"sample count must be nonnegative, got {count!r}")

        if count == 0:
            return array("h")

        self._stop_if_asked()
        wanted = count * CHANNELS
        while len(self._buffer) < wanted and not self._over:
            missing = wanted - len(self._buffer)
            frames = math.ceil(missing / (self._frame_samples * CHANNELS))
            self._rendering.piece_frames = frames
            piece = next(self._pieces, None)
            if piece is None:
                self._over = True
            else:
                self._buffer += piece

        samples = self._buffer[:wanted]
        del self._buffer[:wanted]
        self._started = True
        return samples

    def read_now(self, count: int) -> SampleArray:
        return self.read(count)

    def read_to_end(self) -> Audio:
        self._stop_if_asked()
        from_start = not self._started
        samples, self._buffer = self._buffer, array("h")
        self._rendering.piece_frames = PIECE_FRAMES
        for piece in self._pieces:
            samples += piece

        self._over = self._started = True
        loop = self._rendering.loop if from_start else None
        channels = [samples[channel::CHANNELS] for channel in range(CHANNELS)]
        return Audio(channels, self.sample_rate, loop)

    def stop(self) -> None:
        """Release active notes and keep reading their remaining tails."""
        self._stop_asked = True

    def _stop_if_asked(self) -> None:
        if self._stop_asked and not self._rendering.renderer.stopped:
            self._rendering.stop()
