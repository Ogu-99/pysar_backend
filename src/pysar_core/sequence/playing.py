"""Coordinate sequence clocks and collect playback events.

SequencePlayer is the interface shared by SEQ and JaiSeq engines. PlayerCore supplies common scheduling and voice
tracking for Python players. perform() collects events until an ending or the requested loop and tick limits.
"""

from abc import ABC, abstractmethod
from collections.abc import Iterator, Mapping, Sequence, Set
from dataclasses import dataclass, field
from itertools import islice
from typing import NamedTuple, Protocol

from pysar_core.sequence.clocks import Clock
from pysar_core.sequence.events import End, EndReason, Event, NoteOff, NoteOn, PlayerChange, PlayerParameter
from pysar_core.sequence.loops import RESTRIKE_SECONDS, Loop, LoopFinder, LoopTrack, Snapshot
from pysar_core.sequence.voices import MAX_VOICES, Glide, NoInstruments, Voice, VoiceModel, Voices

DEFAULT_TEMPO = 120
DEFAULT_TIMEBASE = 48

MAX_COMMANDS_PER_TICK = 0x10000
DEFAULT_MAX_TICKS = 250_000


@dataclass(frozen=True, slots=True)
class PlayerWarning:
    tick: int
    track: int | None
    message: str


class Hang(Exception):
    """Stop interpretation when a track repeats commands without yielding a tick."""


class NumberedTrack(Protocol):
    @property
    def number(self) -> int: ...


class SequencePlayer(Protocol):
    warnings: list[PlayerWarning]
    silences: list[tuple[float, float]]

    @property
    def tick(self) -> int: ...

    @property
    def time(self) -> float: ...

    @property
    def ended(self) -> bool: ...

    @property
    def loops(self) -> LoopFinder: ...

    @property
    def loop(self) -> Loop | None: ...

    def state(self) -> object: ...

    @property
    def sounding_until(self) -> float | None: ...

    @property
    def held_voices(self) -> list[int]: ...

    @property
    def unheld_until(self) -> float: ...

    def events(self) -> Iterator[Event]: ...

    def step(self) -> list[Event]: ...

    def end_voice(self, number: int, at: float | None = None) -> None: ...

    def idle_ticks(self, most: int | None = None) -> int: ...

    def skip(self, ticks: int) -> None: ...

    def next_tick_times(self) -> Iterator[float]: ...


class LoopState(NamedTuple):
    flow: tuple[object, ...]
    content: object
    tracks: Sequence[LoopTrack]
    random_flow: int
    parts: Mapping[int, Snapshot] | None = None
    shared: Snapshot = ()
    polling: Set[int] = frozenset()


class PlayerCore(ABC):
    def __init__(
        self,
        clock: Clock,
        *,
        voices: VoiceModel | None = None,
        voice_limit: int = MAX_VOICES,
        release_priority_fix: bool = False,
        ends_reported: bool = False,
    ) -> None:
        if voice_limit <= 0:
            raise ValueError(f"voice_limit must be positive, got {voice_limit!r}")

        self.voice_model = voices if voices is not None else NoInstruments()
        self.ends_reported = ends_reported
        self.tempo = DEFAULT_TEMPO
        self.timebase = DEFAULT_TIMEBASE
        self.tick = 0
        self.time = 0.0
        self._clock = clock
        self.warnings: list[PlayerWarning] = []
        self.ended = False
        self._events: list[Event] = []
        self._voice_count = 0
        self._voices = Voices(voice_limit, release_priority_fix, scheduled=not ends_reported)
        self.loops = LoopFinder()
        self.silences: list[tuple[float, float]] = []
        self._started = False

    @property
    def sounding_until(self) -> float | None:
        voices = self._voices
        return voices.sounding_until if voices.sounding else voices.ended_until

    @property
    def held_voices(self) -> list[int]:
        return [number for number, voice in self._voices.sounding.items() if voice.ends_at is None]

    @property
    def unheld_until(self) -> float:
        voices = self._voices
        ends = [voice.ends_at for voice in voices.sounding.values()]
        foreseen = [end for end in ends if end is not None]
        return max([voices.ended_until, *foreseen])

    def end_voice(self, number: int, at: float | None = None) -> None:
        voice = self._voices.sounding.get(number)
        if voice is not None:
            self._drop(voice, self.time if at is None else at)

    def events(self) -> Iterator[Event]:
        while not self.ended:
            yield from self.step()

    def step(self) -> list[Event]:
        if self.ended:
            raise RuntimeError("cannot advance a sequence after it has ended")

        if not self._started:
            self._started = True
            self._begin()

        self.ended = self._play_tick()
        return self._take_events()

    def _play_tick(self) -> bool:
        try:
            self._run_tracks()
        except Hang:
            self._end(EndReason.HUNG)
            return True

        reason = self._end_reason()
        if reason is not None:
            self._end(reason)
            return True

        self._advance(1)
        if not self.ends_reported:
            self._forget_ended_voices()

        if self.loop is None:
            if self._events:
                self.loops.played(self.tick, self._events)

            if self._jumped():
                self._check_for_loop()

        return False

    def _end_reason(self) -> EndReason | None:
        if self._finished():
            return EndReason.FINISHED

        if self._clock.stopped(self.tempo, self.timebase):
            return EndReason.STALLED

        return self._stall()

    def _advance(self, ticks: int) -> None:
        self.tick += ticks
        self._clock.advance(ticks, self.tempo, self.timebase)
        self.time = self._clock.time

    def idle_ticks(self, most: int | None = None) -> int:
        if not self._started or self.ended:
            return 0

        idle = self._idle_ticks(most)
        if idle is None or idle <= 0:
            return 0

        end = self._voices.next_end()
        if self.ends_reported or end is None:
            return idle

        return self._ticks_before(end, idle)

    def _ticks_before(self, end: float, ticks: int) -> int:
        later = islice(self.next_tick_times(), 1, ticks + 1)
        return sum(1 for time in later if time < end)

    def skip(self, ticks: int) -> None:
        if ticks <= 0:
            return

        self._count_down(ticks)
        self._advance(ticks)

    def next_tick_times(self) -> Iterator[float]:
        return self._clock.times(self.tempo, self.timebase)

    @property
    def loop(self) -> Loop | None:
        return self.loops.loop

    def state(self) -> object:
        flow, content, _, random_flow, *_ = self._loop_state()
        return (self.tempo, self.timebase, flow, content, random_flow)

    def _check_for_loop(self) -> None:
        flow, content, tracks, random_flow, parts, shared, polling = self._loop_state()
        self.loops.check(
            self.tick,
            self.time,
            (self.tempo, self.timebase, *flow),
            content,
            tracks,
            jumped=self._jumped(),
            random_flow=random_flow,
            parts=parts,
            common=(self.tempo, self.timebase, *shared),
            polling=polling,
        )

    def _end(self, reason: EndReason) -> None:
        self._events.append(End(self.tick, self.time, reason))

    def _take_events(self) -> list[Event]:
        events, self._events = self._events, []
        return events

    def report(self, event: Event) -> None:
        self._events.append(event)

    def warn(self, track: NumberedTrack | None, message: str) -> None:
        number = track.number if track is not None else None
        self.warnings.append(PlayerWarning(self.tick, number, message))

    def change(self, parameter: PlayerParameter, value: int) -> None:
        current = self._set(parameter, value)
        if value != current:
            self._events.append(PlayerChange(self.tick, self.time, parameter, value))

    def _set(self, parameter: PlayerParameter, value: int) -> int:
        # Each language owns player controls other than tempo and timebase.
        if parameter is PlayerParameter.TEMPO:
            current, self.tempo = self.tempo, value
        elif parameter is PlayerParameter.TIMEBASE:
            current, self.timebase = self.timebase, value
        else:
            raise ValueError(f"player parameter {parameter.name.lower()!r} is unsupported")

        return current

    def _new_voice_number(self) -> int:
        self._voice_count += 1
        return self._voice_count

    def _add_voice(self, voice: Voice, glide: Glide | None = None) -> None:
        voices, now = self._voices, self.time
        if not voices.sounding and now - voices.ended_until >= RESTRIKE_SECONDS:
            self.silences.append((voices.ended_until, now))

        voices.add(voice, now, glide)

    def _make_room(self, priority: int) -> bool:
        if not self._voices.full:
            return True

        victim = self._voices.victim_for(priority)
        if victim is None:
            return False

        self._steal(victim)
        self._drop(victim, self.time)
        return True

    def _release_voice(
        self,
        track: int,
        voice: Voice,
        *,
        immediately: bool = False,
        release: int | None = None,
        at: float | None = None,
    ) -> None:
        if voice.released and not immediately:
            return

        now = self.time if at is None else at
        self._voices.release(voice, now, immediately=immediately)
        number = voice.number
        event = NoteOff(self.tick, self.time, track, number, immediately, release, at)
        self._events.append(event)

    def _forget_ended_voices(self) -> None:
        for voice in self._voices.take_ended(self.time):
            self._forget(voice)

    def _drop(self, voice: Voice, now: float) -> None:
        self._voices.remove(voice, now)
        self._forget(voice)

    @abstractmethod
    def _begin(self) -> None: ...

    @abstractmethod
    def _run_tracks(self) -> None: ...

    @abstractmethod
    def _finished(self) -> bool: ...

    @abstractmethod
    def _stall(self) -> EndReason | None: ...

    @abstractmethod
    def _jumped(self) -> Set[int]:
        # A previous execution state is reachable again only after a jump.
        ...

    @abstractmethod
    def _loop_state(self) -> LoopState: ...

    @abstractmethod
    def _idle_ticks(self, most: int | None) -> int | None:
        # None denotes an indefinitely idle player. A pending command or control ramp returns zero.
        ...

    @abstractmethod
    def _count_down(self, ticks: int) -> None: ...

    @abstractmethod
    def _forget(self, voice: Voice) -> None: ...

    @abstractmethod
    def _steal(self, voice: Voice) -> None: ...


@dataclass(slots=True)
class Performance:
    events: list[Event]
    end: End | None
    loop: Loop | None
    warnings: list[PlayerWarning]
    duration: float
    sounding_until: float | None
    held: list[NoteOn] = field(default_factory=list)


def perform(player: SequencePlayer, *, loops: int = 0, max_ticks: int = DEFAULT_MAX_TICKS) -> Performance:
    events: list[Event] = []
    at_once = getattr(player, "perform_ticks", None)
    if at_once is not None:
        events = at_once(loops, max_ticks)

    while at_once is None and not player.ended and player.tick < max_ticks:
        loop = player.loop
        if loop is not None and player.tick >= loop.end_tick + loops * loop.ticks:
            break

        events += player.step()
        loop = player.loop
        last = max_ticks
        if loop is not None:
            last = min(last, loop.end_tick + loops * loop.ticks)

        player.skip(player.idle_ticks(last - player.tick))

    return performance_of(player, events)


def performance_of(player: SequencePlayer, events: list[Event]) -> Performance:
    """Describe a player's run from every event it gave since its first step.

    perform() ends with this. A caller that steps a player in a loop of its
    own calls it once that loop stops where perform() would.
    """
    end = events[-1] if events and isinstance(events[-1], End) else None
    held = set(player.held_voices) if end is not None else set()
    return Performance(
        events,
        end,
        player.loop,
        player.warnings,
        player.time,
        player.sounding_until,
        [event for event in events if isinstance(event, NoteOn) and not event.continues and event.voice in held],
    )
