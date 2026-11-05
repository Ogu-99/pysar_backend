"""Detect repeated sequence state and audible loop boundaries.

LoopFinder compares player snapshots after jumps and across independent track periods. It distinguishes exact state
repetition from loops affected by randomness. Loop times are seconds and loop positions are sequence ticks.
"""

import math
from collections.abc import Iterable, Mapping, Sequence, Set
from dataclasses import dataclass
from functools import partial
from typing import NamedTuple, Protocol

from pysar_core.sequence.events import Event, NoteOff, NoteOn, OscillatorChange, TrackChange, TrackEnd, TrackStart

Snapshot = tuple[object, ...]

LONG_LOOP_SECONDS = 60.0
LONG_LOOP_ROUNDS = 4

HEARD_EVENTS = (NoteOff, TrackChange, OscillatorChange, TrackStart, TrackEnd)
HEARD_KINDS = (NoteOn, *HEARD_EVENTS)
RESTRIKE_SECONDS = 10.0


class LoopTrack(Protocol):
    @property
    def number(self) -> int: ...

    @property
    def going_on(self) -> bool: ...

    def place(self) -> Snapshot: ...


@dataclass(frozen=True, slots=True)
class Loop:
    start_tick: int
    start_time: float
    end_tick: int
    end_time: float
    exact: bool = True
    random: bool = False

    @property
    def ticks(self) -> int:
        return self.end_tick - self.start_tick

    @property
    def seconds(self) -> float:
        return self.end_time - self.start_time


class _Seen(NamedTuple):
    tick: int
    time: float
    content: object
    random_flow: int


class _Round(NamedTuple):
    start_tick: int
    start_time: float
    ticks: int
    seconds: float


class LoopFinder:
    def __init__(self) -> None:
        self.loop: Loop | None = None
        self._seen: dict[tuple[object, ...], _Seen] = {}
        self._places: dict[tuple[object, ...], tuple[int, float, int]] = {}
        self._passes: dict[int, tuple[int, float]] = {}
        self._states: dict[tuple[object, ...], tuple[int, float, int]] = {}
        self._last_states: dict[int, Snapshot] = {}
        self._last_tick: int | None = None
        self._last_time = 0.0
        self._rounds: dict[int, _Round] = {}
        self._shared: dict[Snapshot, Snapshot] = {}
        self._heard: dict[int, int] = {}
        self._notes: dict[int, NoteOn] = {}
        self._starts: dict[int, float] = {}
        self.provisional = False

    def adopt(self, loop: Loop) -> None:
        self._found(loop)

    def played(self, tick: int, events: Iterable[Event]) -> None:
        heard = self._heard
        batch = list(events)
        quiet = unheard(batch, self._notes, self._starts)
        for event in batch:
            if isinstance(event, HEARD_KINDS) and id(event) not in quiet:
                heard[event.track] = tick

    def share(self, state: Snapshot) -> Snapshot:
        return self._shared.setdefault(state, state)

    def check(
        self,
        tick: int,
        time: float,
        flow: tuple[object, ...],
        content: object,
        tracks: Sequence[LoopTrack],
        *,
        jumped: Set[int],
        random_flow: int,
        parts: Mapping[int, Snapshot] | None = None,
        common: Snapshot = (),
        polling: Set[int] = frozenset(),
    ) -> None:
        going_on = [track for track in tracks if track.going_on]
        seen = self._seen.get(flow)
        if seen is not None and seen.random_flow == random_flow:
            exact = content == seen.content
            loop = Loop(seen.tick, seen.time, tick, time, exact)
            held = parts is not None and loop.seconds > LONG_LOOP_SECONDS
            whole = loop.ticks
            check = partial(self._check_rounds, tick, time, parts or {}, common)
            if not held or not check(going_on, random_flow, held_whole=whole):
                self._found(loop)

            return

        self._seen[flow] = _Seen(tick, time, content, random_flow)

        for track in tracks:
            if track.number in jumped and track.number not in polling:
                self._check_for_pass(track, tick, time, random_flow)

        if self._passes:
            passing = [track for track in going_on if track.number not in polling]
            passed = all(track.number in self._passes for track in passing)
            if passed and (passing or not polling):
                ticks, seconds = max(self._passes.values())
                loop = Loop(tick - ticks, time - seconds, tick, time, False, random=True)
                self._found(loop)
                return

        if parts is not None:
            self._check_rounds(tick, time, parts, common, going_on, random_flow)

    def _check_for_pass(self, track: LoopTrack, tick: int, time: float, random_flow: int) -> None:
        now = (tick, time, random_flow)
        place = (track.number, track.place())
        start_tick, start_time, random_flow_then = self._places.setdefault(place, now)
        if random_flow_then != random_flow:
            passed = (tick - start_tick, time - start_time)
            self._passes.setdefault(track.number, passed)

    def _check_rounds(
        self,
        tick: int,
        time: float,
        parts: Mapping[int, Snapshot],
        common: Snapshot,
        going_on: list[LoopTrack],
        random_flow: int,
        held_whole: int | None = None,
    ) -> bool:
        rounds = self._rounds

        if rounds:
            numbers = {track.number for track in going_on}
            for number in [number for number in rounds if number not in numbers]:
                del rounds[number]

        next_tick = self._last_tick is not None and self._last_tick == tick - 1
        self._last_tick = tick
        for track in going_on:
            number = track.number
            part = parts.get(number)
            if number in rounds or part is None:
                continue

            if next_tick and self._last_states.get(number) == part:
                seconds = time - self._last_time
                rounds[number] = _Round(tick - 1, self._last_time, 1, seconds)
                continue

            self._last_states[number] = part
            first = self._states.setdefault((common, part), (tick, time, random_flow))
            start_tick, start_time, random_flow_then = first
            if start_tick != tick and random_flow_then == random_flow:
                rounds[number] = _Round(start_tick, start_time, tick - start_tick, time - start_time)

        self._last_time = time
        self.provisional = self._may_come_round(going_on)
        if not going_on:
            return False

        for track in going_on:
            if track.number not in rounds:
                return False

        repeats = {track.number: rounds[track.number] for track in going_on}
        ticks, seconds, held = self._heard_round(repeats)
        if held_whole is not None:
            if not held or ticks >= held_whole:
                return False
        elif not _far_off(list(repeats.values())) and not (held and _held_off(list(repeats.values()), ticks)):
            return False

        latest = max(repeats.values(), key=lambda repeat: repeat.start_tick)
        end_tick = latest.start_tick + ticks
        if held and end_tick < tick:
            start, end = latest.start_time, latest.start_time + seconds
            self._found(Loop(latest.start_tick, start, end_tick, end, False))
            return True

        self.provisional = self.provisional or (held and end_tick > tick)

        if tick - ticks < latest.start_tick:
            return False

        self._found(Loop(tick - ticks, time - seconds, tick, time, False))
        return True

    def _heard_round(self, repeats: Mapping[int, _Round]) -> tuple[int, float, bool]:
        heard = self._heard
        playing = [repeat for number, repeat in repeats.items() if heard.get(number, -1) > repeat.start_tick]

        held = len(playing) > 0 and any(
            heard.get(number, -1) <= repeat.start_tick and repeat.ticks > 1 for number, repeat in repeats.items()
        )
        if not playing:
            playing = list(repeats.values())

        slowest = max(playing, key=lambda repeat: repeat.ticks)
        if _far_off(playing):
            return slowest.ticks, slowest.seconds, held

        rounds = math.lcm(*(repeat.ticks for repeat in playing)) // slowest.ticks
        return rounds * slowest.ticks, rounds * slowest.seconds, held

    def _may_come_round(self, going_on: list[LoopTrack]) -> bool:
        rounds, heard = self._rounds, self._heard
        if not rounds:
            return False

        missing: list[int] = []
        latest: int | None = None
        heard_round = False
        for track in going_on:
            number = track.number
            each = rounds.get(number)
            if each is None:
                missing.append(number)
                continue

            start = each.start_tick
            latest = start if latest is None or start > latest else latest
            heard_round = heard_round or heard.get(number, -1) > start

        if latest is None or not missing or not heard_round:
            return False

        return all(heard.get(number, -1) <= latest for number in missing)

    def _found(self, loop: Loop) -> None:
        self.provisional = False
        self.loop = loop
        self._seen.clear()
        self._places.clear()
        self._passes.clear()
        self._states.clear()
        self._last_states.clear()
        self._last_tick = None
        self._rounds.clear()
        self._shared.clear()
        self._heard.clear()
        self._notes.clear()
        self._starts.clear()


def _far_off(repeats: list[_Round]) -> bool:
    slowest = max(repeats, key=lambda repeat: repeat.ticks)
    whole = math.lcm(*(repeat.ticks for repeat in repeats))
    if whole <= LONG_LOOP_ROUNDS * slowest.ticks:
        return False

    return whole * slowest.seconds / slowest.ticks > LONG_LOOP_SECONDS


def _held_off(repeats: list[_Round], heard_ticks: int) -> bool:
    slowest = max(repeats, key=lambda repeat: repeat.ticks)
    whole = math.lcm(*(repeat.ticks for repeat in repeats))
    seconds = whole * slowest.seconds / slowest.ticks
    return heard_ticks < whole and seconds > LONG_LOOP_SECONDS


def gates_again(note: NoteOn, last: Mapping[int, NoteOn]) -> bool:
    before = last.get(note.voice)
    if not note.continues or before is None:
        return False

    if note.sweep is not None and note.sweep.semitones:
        return False

    return sound_of(note) == sound_of(before)


def unheard(batch: Sequence[Event], notes: dict[int, NoteOn], starts: dict[int, float]) -> set[int]:
    quiet = _struck_again(batch, notes, starts)
    for event in batch:
        if isinstance(event, NoteOn):
            if event.continues and gates_again(event, notes):
                quiet.add(id(event))

            notes[event.voice] = event
            if not event.continues:
                starts[event.voice] = event.time
        elif isinstance(event, NoteOff):
            notes.pop(event.voice, None)

    return quiet


def _struck_again(batch: Sequence[Event], notes: Mapping[int, NoteOn], starts: Mapping[int, float]) -> set[int]:
    struck: set[int] = set()
    new = [event for event in batch if isinstance(event, NoteOn) and not event.continues]
    if not new:
        return struck

    for event in batch:
        if not isinstance(event, NoteOff) or event.immediate:
            continue

        last, start = notes.get(event.voice), starts.get(event.voice)
        if last is None or start is None:
            continue

        for note in new:
            if id(note) not in struck and _strikes_again(note, last, start):
                struck.update((id(event), id(note)))
                break

    return struck


def _strikes_again(note: NoteOn, last: NoteOn, start: float) -> bool:
    if note.track != last.track or note.time - start < RESTRIKE_SECONDS:
        return False

    if note.sweep is not None and note.sweep.semitones:
        return False

    same_instrument = (note.program, note.bank) == (last.program, last.bank)
    return same_instrument and sound_of(note) == sound_of(last)


def sound_of(note: NoteOn) -> tuple[int | None, ...]:
    envelope = (note.attack, note.hold, note.decay, note.sustain, note.release)
    return (note.key, note.velocity, *envelope)
