"""Analyze audible sequence loops within a playback time budget.

HeardAhead runs a separate player to bound the earliest possible audible repetition. Its results guide rendering that
needs loop information before reaching the end. Budget divides this analysis across short wall-clock intervals.
"""

import math
import time
from bisect import bisect_left
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import NamedTuple

from pysar_core.sequence.events import End, Event, NoteOn
from pysar_core.sequence.holding import quiet_from
from pysar_core.sequence.loops import Loop
from pysar_core.sequence.periods import (
    EXACT_LATER_TICKS,
    Heard,
    HeardSigns,
    loop_heard,
    may_go_round_sooner,
    repeats_sooner,
)
from pysar_core.sequence.playing import DEFAULT_MAX_TICKS, Performance, SequencePlayer
from pysar_core.sequence.voices import VoiceModel

FIRST_SECONDS = 0.00025
PIECE_SECONDS = 0.0005


class Budget:
    """Hand out the time that looking ahead may take per step of playback.

    A live preview gets short slices, so that looking ahead never holds up
    its audio. What it finds out then depends on how fast the machine is at
    that moment. unlimit() lifts the limit for renders that have to come out
    the same every time.
    """

    def __init__(self) -> None:
        self._next = FIRST_SECONDS
        self._left = 0.0
        self._limited = True

    def unlimit(self) -> None:
        self._limited = False
        self._left = math.inf

    def begin(self) -> None:
        if not self._limited:
            return

        self._left = self._next
        self._next = min(2 * self._next, PIECE_SECONDS)

    def left(self) -> float:
        return self._left

    @contextmanager
    def spending(self) -> Iterator[None]:
        start = time.perf_counter()
        try:
            yield
        finally:
            self._left = max(0.0, self._left - (time.perf_counter() - start))


class Ahead(NamedTuple):
    loop: Loop | None
    found_on: int
    heard: Loop | None


class HeardAhead:
    def __init__(
        self, new: Callable[[], SequencePlayer], voices: VoiceModel, max_ticks: int = DEFAULT_MAX_TICKS
    ) -> None:
        self._new = new
        self._voices = voices
        self._max_ticks = max_ticks
        self._player: SequencePlayer | None = None
        self._events: list[Event] = []
        self._heard = HeardSigns()
        self._rounds: _Rounds | None = None
        self.done = False
        self.loop: Loop | None = None
        self.found: tuple[Loop | None, int] | None = None
        self._clear = 0

    def bound(self, tick: int, seconds: float) -> int | None:
        if self.done:
            return None

        self._play(seconds=seconds)
        if not self.done and self._clear <= tick:
            for last in (max(2 * self._clear, tick + 1), tick + 1):
                if self._rules_out(last):
                    self._clear = last
                    break
            else:
                # A possible repetition needs another playback pass to confirm its period.
                self._play()

        return None if self.done else self._clear

    def finish(self) -> None:
        self._play()

    def _rules_out(self, last: int) -> bool:
        while not self.done:
            ruled = self._rules(last)
            if isinstance(ruled, bool):
                return ruled

            self._play(until=ruled)

        return True

    def _rules(self, last: int) -> bool | int:
        # A period ending by last cannot exceed last ticks. Two silent spans rule out a later repeat.
        assert self._player is not None
        played = self._player.tick
        heard = self._heard
        ticks, signs = heard.ticks, heard.signs
        index = bisect_left(ticks, last)
        if index == len(ticks):
            need = 2 * last + 1
            return True if played >= need else need

        first = ticks[index]
        need = first + last + 1
        if played < need:
            return need

        sign = signs[first]
        for later in ticks[index + 1 :]:
            period = later - first
            if period > last:
                break

            # Exclude periods that would repeat an event before the candidate boundary.
            if period <= first - last or signs[later] != sign:
                continue

            if self._repeats(period, last, index, played):
                return False

        return True

    def _repeats(self, period: int, last: int, index: int, played: int) -> bool:
        ticks, signs = self._heard.ticks, self._heard.signs
        for tick in ticks[index:]:
            sign = signs[tick]
            later, before = tick + period, tick - period
            if later < played and signs.get(later) != sign:
                return False

            if before >= last and signs.get(before) != sign:
                return False

        return True

    def _play(self, *, seconds: float | None = None, until: int | None = None) -> None:
        player = self._player
        if player is None:
            player = self._player = self._new()

        stop = None if seconds is None else time.perf_counter() + seconds
        heard = self._heard
        while not self.done:
            rounds = self._rounds
            loop = player.loop
            if rounds is not None:
                last = rounds.last
                if player.ended or player.tick >= last:
                    self._round_ends(player, rounds)
                    continue
            elif player.ended or player.tick >= self._max_ticks or (loop is not None and player.tick >= loop.end_tick):
                self._find(player)
                continue
            else:
                last = self._max_ticks if loop is None else loop.end_tick

            if until is not None and player.tick >= until:
                return

            if stop is not None and time.perf_counter() >= stop:
                return

            events = player.step()
            if events:
                self._events += events
                heard.add(events)

            if rounds is None and player.loop is not None:
                last = min(last, player.loop.end_tick)

            player.skip(player.idle_ticks(last - player.tick))

    def _find(self, player: SequencePlayer) -> None:
        events = self._events
        end = events[-1] if events and isinstance(events[-1], End) else None
        held = set(player.held_voices) if end is not None else set()
        notes = [event for event in events if isinstance(event, NoteOn) and not event.continues and event.voice in held]
        performance = Performance(events, end, player.loop, player.warnings, player.time, player.sounding_until, notes)
        loop = player.loop
        over = quiet_from(performance, player.silences) is not None
        self.found = None if over else loop, player.tick
        if loop is None or not may_go_round_sooner(performance, player.silences):
            self._conclude(None)
        elif loop.exact:
            self._conclude((loop.start_tick, loop.ticks, loop.seconds))
        else:
            half = loop.ticks // 2
            signs = self._heard.signs
            if repeats_sooner(events, loop.start_tick + half, half, signs):
                state = player.state()
                self._rounds = _Rounds(loop, state, player.time)
            else:
                self._conclude(None)

    def _round_ends(self, player: SequencePlayer, rounds: "_Rounds") -> None:
        loop = rounds.loop
        if player.ended or player.tick != rounds.last:
            self._conclude(None)
        elif player.state() == rounds.state:
            ticks = rounds.count * loop.ticks
            self._conclude((loop.end_tick, ticks, player.time - rounds.time))
        elif (
            rounds.count == 1 and not repeats_sooner(self._events, loop.end_tick, loop.ticks, self._heard.signs)
        ) or rounds.count * loop.ticks >= EXACT_LATER_TICKS:
            self._conclude(None)
        else:
            rounds.count += 1

    def _conclude(self, exact: tuple[int, int, float] | None) -> None:
        if exact is not None:
            heard = Heard(self._heard.signs, self._heard.times)
            self.loop = loop_heard(self._events, *exact, self._voices, heard)

        self.done = True
        self._player = None
        self._rounds = None
        self._events = []
        self._heard = HeardSigns()


class _Rounds:
    def __init__(self, loop: Loop, state: object, time: float) -> None:
        self.loop = loop
        self.state = state
        self.time = time
        self.count = 1

    @property
    def last(self) -> int:
        return self.loop.end_tick + self.count * self.loop.ticks
