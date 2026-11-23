"""Mix renderers that share one playback clock.

MixRenderer takes loop boundaries and completion timing from its lead renderer. Other layers can keep playing release
tails after the lead finishes.
"""

from array import array
from collections.abc import Generator, Sequence

from pysar_core.rendering.engine import DEFAULT_PAN_CURVE, DEFAULT_PAN_MODE, LoopPass, Loops, Renderer


class MixRenderer(Renderer):
    def __init__(self, lead: Renderer, others: Sequence[Renderer]) -> None:
        lead_clock = (lead.system.sample_rate, lead.system.frame_samples)
        for other in others:
            clock = (other.system.sample_rate, other.system.frame_samples)
            if clock != lead_clock:
                raise ValueError(f"mixed renderer clock {clock!r} differs from lead clock {lead_clock!r}")

        super().__init__(1.0, DEFAULT_PAN_MODE, DEFAULT_PAN_CURVE, lead.system)
        self.lead = lead
        self.parts = list(others)
        self.frame = lead.frame

    @property
    def finished(self) -> bool:
        return self.lead.finished and all(part.finished for part in self.parts)

    def take_time(self) -> None:
        for renderer in (self.lead, *self.parts):
            renderer.take_time()

    def play(self, loops: Loops, last_frame: int | None) -> Generator[bytes, None, LoopPass | None]:
        playing = self.lead.play(loops, last_frame)
        while True:
            try:
                piece = next(playing)
            except StopIteration as done:
                self.frame = self.lead.frame
                if self.lead.stopped and not self.stopped:
                    self.stopped = True
                    self.stopped_frame = self.lead.stopped_frame
                    self._stop_parts()

                result: LoopPass | None = done.value
                return result

            self.frame = self.lead.frame
            yield self._mixed(piece, len(piece))

    def render(self, frames: int) -> bytes:
        if self.finished:
            return b""

        piece = self.lead.render(frames)
        if not piece and not self.lead.finished:
            return piece

        size = len(piece) or frames * self._frame_size
        if self.lead.finished and not piece:
            mixed = self._mixed(b"", size)
            self.frame += len(mixed) // self._frame_size
            return mixed

        self.frame = self.lead.frame
        return self._mixed(piece, size)

    def _mixed(self, piece: bytes, size: int) -> bytes:
        if not self.parts:
            return piece

        pieces = [piece]
        frames = size // self._frame_size
        pieces.extend(part.render(frames) for part in self.parts if not part.finished)
        length = max(map(len, pieces))
        total = array("f")
        total.frombytes(pieces[0].ljust(length, b"\0"))
        for piece in pieces[1:]:
            other = array("f")
            other.frombytes(piece.ljust(length, b"\0"))
            total = array("f", map(float.__add__, total, other))

        return total.tobytes()

    def stop(self) -> None:
        self._mark_stopped()
        self.lead.stop()
        self._stop_parts()

    def _stop_parts(self) -> None:
        for part in self.parts:
            part.stop()

    def load(self) -> None:
        self.lead.load()
        for part in self.parts:
            part.load()

    def loop_end(self, loops: int) -> int | None:
        return self.lead.loop_end(loops)

    def loop_samples(self, loops: int) -> int | None:
        return self.lead.loop_samples(loops)
