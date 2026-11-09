"""Render one picked variation of an Alto sound event.

event_renderer() mixes the picked recordings with their volume, pitch and delay. The layer that ends last leads the
mix, so a short layer can't cut the others off. event_duration() gives the matching length without decoding.

Delays are taken as seconds. The game's group, bus and spatial mix are left out.
"""

from collections.abc import Generator, Sequence

from pysar_core.platform import Family
from pysar_core.rendering.engine import DEFAULT_PAN_CURVE, DEFAULT_PAN_MODE, LoopPass, Loops, Renderer
from pysar_core.rendering.mixing import MixRenderer
from pysar_core.rendering.stream import StreamRenderer
from pysar_core.rendering.systems import SOUND_SYSTEMS
from pysar_core.sounds import Stream
from pysar_core.sounds.streams import StreamTiming
from pysar_core.sounds.timing import Duration


class DelayedRenderer(Renderer):
    """Render silence for a number of frames, then another renderer."""

    def __init__(self, inner: Renderer, frames: int) -> None:
        super().__init__(1.0, DEFAULT_PAN_MODE, DEFAULT_PAN_CURVE, inner.system)
        self.inner = inner
        self.waiting = max(0, frames)

    @property
    def finished(self) -> bool:
        return self.waiting == 0 and self.inner.finished

    def play(self, loops: Loops, last_frame: int | None) -> Generator[bytes, None, LoopPass | None]:
        yield from ()
        return None

    def render(self, frames: int) -> bytes:
        if self.waiting:
            silent = min(frames, self.waiting)
            self.waiting -= silent
            self.frame += silent
            return bytes(silent * self._frame_size)
        piece = self.inner.render(frames)
        self.frame += len(piece) // self._frame_size
        return piece

    def stop(self) -> None:
        self._mark_stopped()
        self.waiting = 0
        self.inner.stop()

    def load(self) -> None:
        self.inner.load()

    def loop_end(self, loops: int) -> int | None:
        return None

    def loop_samples(self, loops: int) -> int | None:
        return None


def layer_seconds(timing: StreamTiming, pitch: float) -> float:
    """Length of a recording at a pitch, up to its loop end when it loops."""
    end = timing.loop[1] if timing.loop else timing.sample_count
    return end / timing.sample_rate / pitch


def event_duration(timings: Sequence[tuple[StreamTiming, float, float]]) -> Duration:
    """Length of a mix of (timing, pitch, delay) layers. It loops when its last-ending layer loops undelayed."""
    if not timings:
        return Duration(0.0)
    lead = max(timings, key=lambda layer: layer[2] + layer_seconds(layer[0], layer[1]))
    timing, pitch, delay = lead
    seconds = delay + layer_seconds(timing, pitch)
    if timing.loop is None or delay > 0:
        return Duration(seconds)
    start = delay + timing.loop[0] / timing.sample_rate / pitch
    return Duration(seconds, (start, seconds))


def event_renderer(layers: Sequence[tuple[Stream, float, float, float]]) -> Renderer:
    """Mix (stream, volume, pitch, delay) layers. Delays are in seconds.

    Raises:
        ValueError: If there are no layers.
    """
    if not layers:
        raise ValueError("an event mix needs at least one layer")
    system = SOUND_SYSTEMS[Family.ALTO]
    ends = []
    renderers: list[Renderer] = []
    for stream, volume, pitch, delay in layers:
        tracks = (1 << len(stream.tracks)) - 1
        renderer: Renderer = StreamRenderer(stream, tracks=tracks, volume=volume, pitch=pitch, system=system)
        frames = system.frames_in(max(0.0, delay))
        if frames:
            renderer = DelayedRenderer(renderer, frames)
        renderers.append(renderer)
        audio = stream.audio
        end = audio.loop[1] if audio.loop else audio.sample_count
        ends.append(max(0.0, delay) + end / audio.sample_rate / pitch)
    lead_index = max(range(len(renderers)), key=ends.__getitem__)
    lead = renderers.pop(lead_index)
    return MixRenderer(lead, renderers) if renderers else lead
