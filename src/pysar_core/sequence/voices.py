"""Track sequence voice lifetimes and priority-based stealing.

Voices schedules natural endings and releases without rendering samples. VoiceInfo supplies durations in seconds from
an instrument model. The oldest voice among the lowest priorities is the first candidate for replacement.
"""

import heapq
from dataclasses import dataclass, field
from typing import Protocol

from pysar_core.sequence.events import NoteOn

MAX_VOICES = 96

RELEASE_PRIORITY = 1


@dataclass(frozen=True, slots=True)
class VoiceInfo:
    duration: float | None = None
    release: float = 0.0
    peak_release: float = 0.0
    decay: tuple[float, float] = (0.0, 0.0)
    alternate_assign: int = 0
    ignores_note_off: bool = False

    def release_after(self, held: float) -> float:
        start, end = self.decay
        if held >= end:
            return self.release

        if held <= start:
            return self.peak_release

        done = (held - start) / (end - start)
        return self.peak_release + (self.release - self.peak_release) * done


class VoiceModel(Protocol):
    def voice_info(self, note: NoteOn) -> VoiceInfo | None: ...


class NoInstruments:
    def voice_info(self, note: NoteOn) -> VoiceInfo:
        return VoiceInfo()


@dataclass(eq=False, slots=True)
class Voice:
    number: int
    track: int
    key: int
    length: int
    info: VoiceInfo
    priority: int
    released: bool = False
    started: float = 0.0
    ends_at: float | None = None
    order: int = 0


@dataclass(slots=True)
class Voices:
    limit: int = MAX_VOICES
    release_priority_fix: bool = False
    scheduled: bool = True
    sounding: dict[int, Voice] = field(default_factory=dict)
    ended_until: float = 0.0
    _endings: list[tuple[float, int]] = field(default_factory=list, init=False)
    _order: int = field(default=0, init=False)

    @property
    def full(self) -> bool:
        return len(self.sounding) >= self.limit

    def victim_for(self, priority: int) -> Voice | None:
        lowest = min(self.sounding.values(), key=lambda voice: (voice.priority, voice.order))
        return lowest if lowest.priority <= priority else None

    def add(self, voice: Voice, now: float) -> None:
        voice.order = self._next_order()
        voice.started = now
        self.sounding[voice.number] = voice
        if voice.info.duration is not None:
            self._end_at(voice, now + voice.info.duration)

    def release(self, voice: Voice, now: float, *, immediately: bool = False) -> None:
        if not voice.released and not self.release_priority_fix:
            voice.priority = RELEASE_PRIORITY
            voice.order = self._next_order()

        voice.released = True
        held = now - voice.started
        release = voice.info.release_after(held) if held > 0 else 0.0
        self._end_at(voice, now if immediately else now + release)

    def remove(self, voice: Voice, now: float) -> None:
        if self.sounding.pop(voice.number, None) is not None:
            self.ended_until = max(self.ended_until, now)

    def next_end(self) -> float | None:
        return self._endings[0][0] if self._endings else None

    def take_ended(self, now: float) -> list[Voice]:
        ended = []
        while self._endings and self._endings[0][0] <= now:
            end, number = heapq.heappop(self._endings)
            voice = self.sounding.get(number)
            if voice is not None and voice.ends_at == end:
                del self.sounding[number]
                ended.append(voice)
                self.ended_until = max(self.ended_until, end)

        return ended

    @property
    def sounding_until(self) -> float | None:
        ends = [voice.ends_at for voice in self.sounding.values()]
        if any(end is None for end in ends):
            return None

        return max((end for end in ends if end is not None), default=None)

    def _end_at(self, voice: Voice, end: float) -> None:
        if voice.ends_at is not None and voice.ends_at <= end:
            return

        voice.ends_at = end
        if self.scheduled:
            heapq.heappush(self._endings, (end, voice.number))

    def _next_order(self) -> int:
        self._order += 1
        return self._order
