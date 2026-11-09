"""Track sequence voice lifetimes and priority-based stealing.

Voices schedules natural endings and releases without rendering samples. VoiceInfo supplies durations in seconds from
an instrument model. WavePlay follows a one-shot wave through ties and sweeps that change its playback rate.
The oldest voice among the lowest priorities is the first candidate for replacement.
"""

import heapq
import math
from dataclasses import dataclass, field
from typing import Protocol

from pysar_core.sequence.events import NoteOn

MAX_VOICES = 96

RELEASE_PRIORITY = 1

SEMITONES_PER_OCTAVE = 12

# (until, first, last): a pitch offset in semitones moving linearly from first to last until a time in seconds
Glide = tuple[float, float, float]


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


@dataclass(frozen=True, slots=True)
class WavePlay:
    """A one-shot wave's remaining length and playback rate from since.

    left is in seconds at the pitch the voice started with. semitones offsets that pitch.
    A glide adds to the offset until it ends.
    """

    left: float
    since: float
    semitones: float = 0.0
    glide: Glide | None = None

    def end(self) -> float:
        left, start = self.left, self.since
        glide = self._glide()
        if glide is not None:
            until, first, last = glide
            played = _played(until - start, until - start, first, last)
            if played >= left:
                return start + _lasting(left, until - start, first, last)

            left, start = left - played, until

        return start + left / _rate(self.semitones)

    def left_at(self, now: float) -> float:
        left, start = self.left, self.since
        glide = self._glide()
        if glide is not None:
            until, first, last = glide
            if now <= until:
                return max(left - _played(now - start, until - start, first, last), 0.0)

            left, start = left - _played(until - start, until - start, first, last), until

        return max(left - (now - start) * _rate(self.semitones), 0.0)

    def _glide(self) -> Glide | None:
        if self.glide is None or self.glide[0] <= self.since:
            return None

        until, first, last = self.glide
        return until, self.semitones + first, self.semitones + last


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
    wave: WavePlay | None = None
    release_end: float | None = None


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

    def add(self, voice: Voice, now: float, glide: Glide | None = None) -> None:
        voice.order = self._next_order()
        voice.started = now
        self.sounding[voice.number] = voice
        if voice.info.duration is not None:
            voice.wave = WavePlay(voice.info.duration, now, glide=glide)
            self._end_at(voice, voice.wave.end())

    def retune(self, voice: Voice, now: float, semitones: float, glide: Glide | None = None) -> None:
        """Move a sounding voice's key by semitones and replace its glide, as ties do."""
        wave = voice.wave
        if wave is None:
            return

        voice.wave = WavePlay(wave.left_at(now), now, wave.semitones + semitones, glide)
        end = voice.wave.end()
        if voice.release_end is not None:
            end = min(end, voice.release_end)

        self._schedule(voice, end)

    def release(self, voice: Voice, now: float, *, immediately: bool = False) -> None:
        if not voice.released and not self.release_priority_fix:
            voice.priority = RELEASE_PRIORITY
            voice.order = self._next_order()

        voice.released = True
        held = now - voice.started
        release = voice.info.release_after(held) if held > 0 else 0.0
        end = now if immediately else now + release
        voice.release_end = end if voice.release_end is None else min(voice.release_end, end)
        self._end_at(voice, end)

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
        if voice.ends_at is None or end < voice.ends_at:
            self._schedule(voice, end)

    def _schedule(self, voice: Voice, end: float) -> None:
        voice.ends_at = end
        if self.scheduled:
            heapq.heappush(self._endings, (end, voice.number))

    def _next_order(self) -> int:
        self._order += 1
        return self._order


def _played(seconds: float, span: float, first: float, last: float) -> float:
    """Seconds of wave played in the first seconds of a span whose offset moves linearly from first to last."""
    if first == last:
        return seconds * _rate(first)

    slope = (last - first) / span * math.log(2) / SEMITONES_PER_OCTAVE
    return _rate(first) * math.expm1(slope * seconds) / slope


def _lasting(left: float, span: float, first: float, last: float) -> float:
    """Seconds into a span that play left seconds of wave."""
    if first == last:
        return left / _rate(first)

    slope = (last - first) / span * math.log(2) / SEMITONES_PER_OCTAVE
    return math.log1p(left * slope / _rate(first)) / slope


def _rate(semitones: float) -> float:
    return 2 ** (semitones / SEMITONES_PER_OCTAVE)
