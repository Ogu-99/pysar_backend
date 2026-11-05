"""Detect sustained notes and silent endings during sequence playback.

HoldWatch compares emitted events to separate held sounds from repeated attacks. Foresight advances a separate player
for renderers that need this information early. quiet_from() and silent_tail() inspect completed performances.
"""

import time
from collections.abc import Collection, Iterable, Sequence
from itertools import groupby
from operator import attrgetter

from pysar_core.sequence.events import Event, NoteOff, NoteOn
from pysar_core.sequence.loops import LONG_LOOP_SECONDS, RESTRIKE_SECONDS, Loop, gates_again, sound_of
from pysar_core.sequence.playing import DEFAULT_MAX_TICKS, Performance, SequencePlayer

QUIET_VELOCITY = 1
LONG_SILENCE_SECONDS = LONG_LOOP_SECONDS


class HoldWatch:
    def __init__(self) -> None:
        self.last_change = -1
        self.last_change_time = 0.0
        self._started: dict[int, NoteOn] = {}
        self._last: dict[int, NoteOn] = {}
        self._released: set[int] = set()
        self._gated: list[tuple[int, int]] = []
        self._struck: list[tuple[int, int, int]] = []
        self._before: dict[int, int] = {}
        self._after: dict[int, int] = {}

    def add(self, events: Iterable[Event]) -> None:
        for _, tick_events in groupby(events, key=attrgetter("tick")):
            batch = list(tick_events)
            struck = self._struck_again(batch)
            for event in batch:
                self._add(event, struck)

    @property
    def strikes_again(self) -> bool:
        return bool(self._struck)

    def _add(self, event: Event, struck: dict[int, int]) -> None:
        note = event if isinstance(event, NoteOn) else None
        if note is not None and note.voice in struck:
            before = struck[note.voice]
            self._struck.append((note.tick, before, note.voice))
            self._before[note.voice] = before
        elif isinstance(event, NoteOff) and event.voice in self._after:
            # A matching attack replaces this voice in the same tick.
            pass
        elif note is not None and gates_again(note, self._last):
            self._gated.append((note.tick, note.voice))
        else:
            self.last_change, self.last_change_time = event.tick, event.time
            self._gated.clear()
            self._struck.clear()

        if isinstance(event, NoteOff):
            self._released.add(event.voice)

        if note is not None:
            if not note.continues:
                self._started[note.voice] = note

            self._last[note.voice] = note

    def _struck_again(self, batch: list[Event]) -> dict[int, int]:
        released = [
            event.voice
            for event in batch
            if isinstance(event, NoteOff)
            and not event.immediate
            and event.voice in self._started
            and event.voice not in self._released
        ]
        struck: dict[int, int] = {}
        for voice in released:
            last, started = self._last[voice], self._started[voice]
            for note in batch:
                if (
                    isinstance(note, NoteOn)
                    and not note.continues
                    and note.voice not in struck
                    and note.time - started.time >= RESTRIKE_SECONDS
                    and _sounds_alike(note, last)
                ):
                    struck[note.voice] = voice
                    break

        for note_voice, voice in struck.items():
            self._after[voice] = note_voice

        return struck

    def held_notes(self, loop: Loop, held: Collection[int]) -> list[NoteOn] | None:
        start = loop.start_tick
        if not held or self.last_change >= start:
            return None

        held = set(held)
        struck = [(before, after) for tick, before, after in self._struck if tick >= start]
        if loop.random and not struck:
            return None

        gated = {voice for tick, voice in self._gated if tick >= start}
        if not gated <= held | {before for before, _ in struck}:
            return None

        if any(self._last_of(after) not in held for _, after in struck):
            return None

        holding = {self._first_of(voice) for voice in held}
        return [note for voice, note in self._started.items() if voice in holding]

    def _last_of(self, voice: int) -> int:
        while voice in self._after:
            voice = self._after[voice]

        return voice

    def _first_of(self, voice: int) -> int:
        while voice in self._before and self._started[voice].tick > self.last_change:
            voice = self._before[voice]

        return voice


def held_later(watch: HoldWatch, loop: Loop) -> bool:
    if loop.exact or loop.random:
        return False

    return loop.end_time - watch.last_change_time >= RESTRIKE_SECONDS


def next_time_through(loop: Loop) -> Loop:
    ticks, seconds = loop.ticks, loop.seconds
    end_tick, end_time = loop.end_tick + ticks, loop.end_time + seconds
    return Loop(loop.end_tick, loop.end_time, end_tick, end_time, loop.exact, loop.random)


def silent_tail(performance: Performance) -> float | None:
    loop, until = performance.loop, performance.sounding_until
    if loop is None or loop.random or until is None:
        return None

    notes = [event for event in performance.events if isinstance(event, NoteOn)]
    if not any(note.velocity > QUIET_VELOCITY for note in notes):
        return None

    if notes[-1].tick >= loop.start_tick:
        return None

    return max(notes[-1].time, until)


def quiet_from(performance: Performance, silences: Sequence[tuple[float, float]]) -> float | None:
    if not silences:
        return None

    heard = next(
        (event.time for event in performance.events if isinstance(event, NoteOn) and event.velocity > QUIET_VELOCITY),
        None,
    )

    if heard is None:
        return None

    return next((start for start, end in silences if start >= heard and end - start >= LONG_SILENCE_SECONDS), None)


def _sounds_alike(note: NoteOn, last: NoteOn) -> bool:
    if note.track != last.track or (note.sweep is not None and note.sweep.semitones):
        return False

    same_instrument = (note.program, note.bank) == (last.program, last.bank)
    return same_instrument and sound_of(note) == sound_of(last)


class Foresight:
    def __init__(self, player: SequencePlayer, max_ticks: int = DEFAULT_MAX_TICKS) -> None:
        # Drop the look-ahead player after its held-note boundary is settled.
        self._player: SequencePlayer | None = player
        self._max_ticks = max_ticks
        self._watch = HoldWatch()
        self.holds_from: int | None = None
        self.loop: Loop | None = None
        self.found_on: int | None = None
        self._notes = 0
        self._last_note = -1
        self._more_notes = True
        self._heard = False
        self._silences = 0
        self._strikes: set[int] = set()

    def first_hold(self, tick: int) -> int | None:
        self._play_past(tick)
        if self._player is not None:
            return self._watch.last_change + 1

        if self.holds_from is None:
            return None

        return max(tick, self.holds_from)

    def holds(self, tick: int) -> bool:
        return self.first_hold(tick) == tick and self._player is None

    def plays_more(self, played: int) -> bool:
        while self._player is not None and self._notes <= played:
            self._advance(self._player)

        return self._notes > played or self._more_notes

    def found_loop(self) -> Loop | None:
        self._play_past(self._max_ticks)
        return self.loop

    def hold_known(self, tick: int, seconds: float) -> bool:
        stop = time.perf_counter() + seconds
        while self._player is not None and self._watch.last_change < tick:
            if time.perf_counter() >= stop:
                return False

            self._advance(self._player)

        return True

    def play_ahead(self, seconds: float) -> None:
        stop = time.perf_counter() + seconds
        while self._player is not None and time.perf_counter() < stop:
            self._advance(self._player)

    def reach(self, tick: int) -> None:
        while self._player is not None and self._player.tick <= tick:
            self._advance(self._player)

    def strikes_on(self, tick: int) -> bool:
        player = self._player
        return tick in self._strikes or (player is not None and tick >= player.tick)

    def _play_past(self, tick: int) -> None:
        while self._player is not None and self._watch.last_change < tick:
            self._advance(self._player)

    def _advance(self, player: SequencePlayer) -> None:
        loop = player.loop
        if loop is not None or player.ended or player.tick >= self._max_ticks:
            self._settle(player)
            return

        events = player.step()
        if self._goes_quiet(player):
            return

        self._take(events)

        loop = player.loop
        last = self._max_ticks
        if loop is not None:
            last = min(last, loop.end_tick)

        player.skip(player.idle_ticks(last - player.tick))

    def _settle(self, player: SequencePlayer) -> None:
        loop = self.loop = player.loop
        self.found_on = player.tick
        if loop is not None:
            watch = self._watch
            notes = watch.held_notes(loop, player.held_voices)
            if notes is None and held_later(watch, loop):
                if self._play_to(player, loop.end_tick + loop.ticks):
                    return

                notes = watch.held_notes(next_time_through(loop), player.held_voices)

            self.holds_from = None if notes is None else watch.last_change + 1
            self._more_notes = loop.random or self._last_note >= loop.start_tick

        self._player = None

    def _play_to(self, player: SequencePlayer, tick: int) -> bool:
        while not player.ended and player.tick < tick:
            events = player.step()
            if self._goes_quiet(player):
                return True

            self._take(events)
            player.skip(player.idle_ticks(tick - player.tick))

        return False

    def _take(self, events: list[Event]) -> None:
        self._watch.add(events)
        for event in events:
            if isinstance(event, NoteOff) or (isinstance(event, NoteOn) and not event.continues):
                self._strikes.add(event.tick)
                break
        for event in events:
            if isinstance(event, NoteOn):
                self._notes += 1
                self._last_note = event.tick
                self._heard = self._heard or event.velocity > QUIET_VELOCITY

    def _goes_quiet(self, player: SequencePlayer) -> bool:
        silences = player.silences
        if len(silences) == self._silences:
            return False

        self._silences = len(silences)
        start, end = silences[-1]
        if not self._heard or end - start < LONG_SILENCE_SECONDS:
            return False

        self.loop, self.found_on, self.holds_from = None, player.tick, None
        self._more_notes = False
        self._player = None
        return True
