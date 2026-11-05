"""Check whether translated SEQ code preserves its recorded performance.

plays_alike() compares audible events by sequence tick. It ignores hardware note releases and controller report order.
The product of both volume controllers may differ by one quantization step per controller. Callers name other accepted
losses through ignored settings. Hardware rendering differences are outside this comparison.
"""

import enum
from bisect import bisect_right
from dataclasses import dataclass, field, replace
from operator import itemgetter

from pysar_core.pasting.sequences import Played, performed
from pysar_core.sequence.commands import FULL_VOLUME
from pysar_core.sequence.events import (
    Event,
    NoteOff,
    NoteOn,
    PlayerChange,
    PlayerParameter,
    TrackChange,
    TrackParameter,
)

FIRST_LFO = 0


VOLUMES_APART = 2 * FULL_VOLUME

VOLUMES = (TrackParameter.VOLUME, TrackParameter.VOLUME2)


class NoteSetting(enum.Enum):
    """Identify note properties that may be omitted from a performance comparison."""

    HOLD = enum.auto()

    INITIAL_PAN = enum.auto()


Ignored = frozenset[TrackParameter | PlayerParameter | NoteSetting]


@dataclass(slots=True)
class _Heard:
    events: list[Event] = field(default_factory=list)

    volumes: dict[int, list[tuple[int, int]]] = field(default_factory=dict)


def plays_alike(played: Played, ignoring: Ignored = frozenset()) -> bool:
    """Compare code playback with recorded events after removing explicitly ignored settings."""
    events = performed(played.code, played.label, played.instruments)
    expected, actual = _heard(played.events, ignoring), _heard(events, ignoring)
    if expected is None or actual is None or expected.events != actual.events:
        return False

    tracks = expected.volumes.keys() | actual.volumes.keys()
    return all(_volumes_alike(expected.volumes.get(track, []), actual.volumes.get(track, [])) for track in tracks)


def _heard(events: list[Event], ignoring: Ignored) -> _Heard | None:

    kept = [
        _without_ignored(replace(event, time=0.0), ignoring)
        for event in _without_hardware_note_offs(events)
        if _parameter(event) not in ignoring
    ]
    extra = [event for event in kept if _beyond_first_lfo(event)]
    if any(
        isinstance(event, TrackChange) and event.parameter is TrackParameter.MOD_DEPTH and event.value
        for event in extra
    ):
        return None

    heard = _Heard()
    levels: dict[int, tuple[int, int]] = {}
    for event in _in_order([event for event in kept if not _beyond_first_lfo(event)]):
        if not isinstance(event, TrackChange) or event.parameter not in VOLUMES:
            heard.events.append(event)
            continue

        volume, volume2 = levels.get(event.track, (FULL_VOLUME, FULL_VOLUME))
        if event.parameter is TrackParameter.VOLUME:
            volume = event.value
        else:
            volume2 = event.value

        levels[event.track] = volume, volume2
        timeline = heard.volumes.setdefault(event.track, [])
        timeline.append((event.tick, volume * volume2))

    return heard


def _without_ignored(event: Event, ignoring: Ignored) -> Event:
    if not isinstance(event, NoteOn):
        return event

    if NoteSetting.HOLD in ignoring:
        event = replace(event, hold=None)

    if NoteSetting.INITIAL_PAN in ignoring:
        event = replace(event, initial_pan=0)

    return event


def _without_hardware_note_offs(events: list[Event]) -> list[Event]:
    """Remove note releases already implied by note duration or a previous release."""
    ends: dict[int, int] = {}
    releasing: set[int] = set()
    kept = []
    for event in events:
        if isinstance(event, NoteOn):
            releasing.discard(event.voice)
            if event.length is None:
                ends.pop(event.voice, None)
            else:
                ends[event.voice] = event.tick + event.length
        elif isinstance(event, NoteOff):
            end = ends.get(event.voice)
            released = event.voice in releasing or (end is not None and end <= event.tick)
            if event.immediate and released:
                continue

            if not event.immediate:
                releasing.add(event.voice)
                if event.release is None and end == event.tick:
                    continue

        kept.append(event)

    return kept


def _beyond_first_lfo(event: Event) -> bool:
    return isinstance(event, TrackChange) and event.lfo > FIRST_LFO


def _parameter(event: Event) -> TrackParameter | PlayerParameter | None:
    if isinstance(event, TrackChange | PlayerChange):
        return event.parameter

    return None


def _volumes_alike(first: list[tuple[int, int]], second: list[tuple[int, int]]) -> bool:
    ticks = sorted({tick for tick, _ in first} | {tick for tick, _ in second})
    return all(abs(_volume_at(first, tick) - _volume_at(second, tick)) <= VOLUMES_APART for tick in ticks)


def _volume_at(timeline: list[tuple[int, int]], tick: int) -> int:
    changes = bisect_right(timeline, tick, key=itemgetter(0))
    return timeline[changes - 1][1] if changes else FULL_VOLUME * FULL_VOLUME


def _in_order(events: list[Event]) -> list[Event]:
    ordered: list[Event] = []
    batch: list[TrackChange] = []
    for event in events:
        if isinstance(event, TrackChange) and _same_report(batch, event):
            batch.append(event)
            continue

        ordered += _reported(batch)
        batch = []
        if isinstance(event, TrackChange):
            batch.append(event)
        else:
            ordered.append(event)

    return ordered + _reported(batch)


def _reported(batch: list[TrackChange]) -> list[TrackChange]:
    return sorted(batch, key=lambda change: (change.parameter.value, change.lfo))


def _same_report(batch: list[TrackChange], change: TrackChange) -> bool:
    if not batch:
        return True

    first = batch[0]
    return (first.tick, first.track) == (change.tick, change.track)
