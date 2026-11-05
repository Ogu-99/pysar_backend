"""Find the shortest audible period within a sequence performance.

heard_loop_of() compares note and control events after state-loop detection. It can replay a sequence to confirm a
later exact period. Voice settling times prevent moving the loop boundary into an audible attack.
"""

import copy
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import fields
from itertools import groupby
from operator import attrgetter
from typing import NamedTuple

from pysar_core.sequence.events import Event, NoteOff, NoteOn, PlayerChange
from pysar_core.sequence.holding import quiet_from, silent_tail
from pysar_core.sequence.loops import HEARD_KINDS, LONG_LOOP_SECONDS, Loop, unheard
from pysar_core.sequence.playing import DEFAULT_MAX_TICKS, Performance, SequencePlayer, perform
from pysar_core.sequence.randomness import RandomSource
from pysar_core.sequence.voices import VoiceModel

MILLISECONDS_PER_SECOND = 1000
EXACT_LATER_TICKS = 20 * DEFAULT_MAX_TICKS

_UNHEARD_FIELDS = frozenset({"tick", "time", "voice", "at"})


class HeardLoop(NamedTuple):
    start_tick: int
    start_time: float
    ticks: int


class Heard(NamedTuple):
    signs: dict[int, tuple[object, ...]]
    times: dict[int, float]


def heard_loop_of(
    performance: Performance,
    silences: Sequence[tuple[float, float]],
    again: Callable[[], SequencePlayer],
    voices: VoiceModel,
) -> Loop | None:
    loop = performance.loop
    if loop is None or not may_go_round_sooner(performance, silences):
        return None

    played = (performance.events, loop.start_tick, loop.ticks, loop.seconds)
    if not loop.exact:
        half = loop.ticks // 2
        if not repeats_sooner(performance.events, loop.start_tick + half, half):
            return None

        later = _exact_later(again, loop)
        if later is None:
            return None

        played = later

    return loop_heard(*played, voices)


def may_go_round_sooner(performance: Performance, silences: Sequence[tuple[float, float]]) -> bool:
    loop = performance.loop
    if loop is None or loop.random or loop.seconds <= LONG_LOOP_SECONDS:
        return False

    if quiet_from(performance, silences) is not None:
        return False

    return silent_tail(performance) is None


def loop_heard(
    events: Sequence[Event], start: int, ticks: int, seconds: float, voices: VoiceModel, heard: Heard | None = None
) -> Loop | None:
    def settles(note: NoteOn) -> float:
        info = voices.voice_info(note)
        return 0.0 if info is None else info.decay[1]

    found = heard_loop(events, start, ticks, seconds, settles, heard)
    if found is None:
        return None

    end_tick = found.start_tick + found.ticks
    end = found.start_time + seconds * found.ticks / ticks
    return Loop(found.start_tick, found.start_time, end_tick, end, True)


def player_ahead(new: Callable[..., SequencePlayer], random: RandomSource | None) -> SequencePlayer:
    return new(random=copy.deepcopy(random))


def _exact_later(again: Callable[[], SequencePlayer], loop: Loop) -> tuple[list[Event], int, int, float] | None:
    player = again()
    first = perform(player)
    state, time = player.state(), player.time
    events = list(first.events)
    rounds = 0
    while rounds * loop.ticks < EXACT_LATER_TICKS:
        rounds += 1
        last = loop.end_tick + rounds * loop.ticks
        events += perform(player, loops=rounds, max_ticks=last + 1).events
        if player.ended or player.tick != last:
            return None

        if player.state() == state:
            return events, loop.end_tick, rounds * loop.ticks, player.time - time

        if rounds == 1 and not repeats_sooner(events, loop.end_tick, loop.ticks):
            return None

    return None


def heard_loop(
    events: Sequence[Event],
    start_tick: int,
    ticks: int,
    seconds: float,
    settles: Callable[[NoteOn], float],
    heard: Heard | None = None,
) -> HeardLoop | None:
    heard = _heard_on(events) if heard is None else heard
    signs = heard.signs
    end = start_tick + ticks
    loop = {tick - start_tick: sign for tick, sign in signs.items() if start_tick <= tick < end}
    if not loop:
        return None

    period = next(
        (
            each
            for each in _divisors(ticks)
            if all(loop.get((tick + each) % ticks) == sign for tick, sign in loop.items())
        ),
        None,
    )
    if period is None:
        return None

    def later(tick: int) -> tuple[object, ...] | None:
        if tick < start_tick:
            return signs.get(tick)

        return loop.get((tick - start_tick) % ticks)

    first = start_tick
    while first > 0 and signs.get(first - 1) == later(first - 1 + period):
        first -= 1

    times = heard.times
    settled = _settled(events, first, settles, seconds / ticks)
    first = min((tick for tick, time in times.items() if tick >= first and time >= settled), default=end)
    if first >= end:
        return None

    return HeardLoop(first, times[first], period)


def repeats_sooner(
    events: Iterable[Event], start_tick: int, ticks: int, signs: Mapping[int, tuple[object, ...]] | None = None
) -> bool:
    if signs is None:
        signs = _heard_on(events).signs
    end = start_tick + ticks
    stretch = sorted(tick for tick in signs if start_tick <= tick < end)
    if not stretch:
        return False

    first = stretch[0]
    for later in stretch[1:]:
        period = later - first
        if 2 * period > ticks:
            break

        if signs[later] == signs[first] and all(
            signs.get(tick + period) == signs[tick] for tick in stretch if tick + period < end
        ):
            return True

    return False


class HeardSigns:
    def __init__(self) -> None:
        self._notes: dict[int, NoteOn] = {}
        self._starts: dict[int, float] = {}
        self._keys: dict[int, int] = {}
        self.signs: dict[int, tuple[object, ...]] = {}
        self.times: dict[int, float] = {}
        self.ticks: list[int] = []

    def add(self, batch: list[Event]) -> None:
        tick = batch[0].tick
        self.times[tick] = batch[0].time
        quiet = unheard(batch, self._notes, self._starts)
        keys = self._keys
        heard = []
        for event in batch:
            if isinstance(event, NoteOn):
                keys[event.voice] = event.key

            if id(event) in quiet:
                continue

            if isinstance(event, (*HEARD_KINDS, PlayerChange)):
                heard.append(_sign(event, keys))

        if heard:
            self.signs[tick] = tuple(heard)
            self.ticks.append(tick)


def _heard_on(events: Iterable[Event]) -> Heard:
    heard = HeardSigns()
    for _, group in groupby(events, attrgetter("tick")):
        heard.add(list(group))

    return Heard(heard.signs, heard.times)


def _settled(events: Iterable[Event], tick: int, settles: Callable[[NoteOn], float], tick_seconds: float) -> float:
    settled = 0.0
    for event in events:
        if event.tick >= tick:
            break

        if not isinstance(event, NoteOn):
            continue

        sweep = event.sweep
        sweeping = 0.0
        if sweep is not None and sweep.semitones:
            if sweep.in_milliseconds or sweep.in_subframes:
                sweeping = sweep.length / MILLISECONDS_PER_SECOND
            else:
                sweeping = sweep.length * tick_seconds

        settled = max(settled, event.time + max(settles(event), sweeping))

    return settled


def _divisors(number: int) -> list[int]:
    small = [each for each in range(1, math.isqrt(number) + 1) if number % each == 0]
    large = [number // each for each in small]
    return sorted({*small, *large} - {number})


def _sign(event: Event, keys: dict[int, int]) -> tuple[object, ...]:
    values: list[object] = [type(event).__name__]
    values += [getattr(event, field.name) for field in fields(event) if field.name not in _UNHEARD_FIELDS]
    if isinstance(event, NoteOff):
        values.append(keys.get(event.voice))
        values.append(None if event.at is None else round(event.at - event.time, 9))

    return tuple(values)
