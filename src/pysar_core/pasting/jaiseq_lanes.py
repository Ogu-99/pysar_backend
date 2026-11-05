"""Assign score notes to JaiSeq tracks and voice slots.

lanes() separates notes by envelope and allocates child tracks for overlapping voices. Ties and pitch sweeps use gate
notes. Loop boundaries can move within the original loop to avoid cutting gate notes. None means allocation failed.
"""

import bisect
from collections.abc import Iterable
from dataclasses import dataclass, field, replace

from pysar_core.pasting.envelopes import NoteEnvelope
from pysar_core.pasting.scores import InstrumentKey, Score, ScoreNote, ScoreTrack

SLOTS = range(1, 8)
GATE_SLOT = 0
# Child zero is muted by the game in rhythm-music tracks.
FIRST_LANE = 1
MAX_LANES = 15


@dataclass(frozen=True, slots=True)
class Played:
    note: ScoreNote
    slot: int
    tick: int
    end: int | None


@dataclass(slots=True)
class Lane:
    """Group notes sharing an envelope. None uses each instrument's own envelope."""

    gate: bool
    envelope: NoteEnvelope | None
    intro: list[Played] = field(default_factory=list)
    body: list[Played] = field(default_factory=list)


@dataclass(slots=True)
class TrackLanes:
    """Store a track's voice allocation and adjusted loop bounds.

    The first lane uses the parent track. Remaining lanes become children. loop_start is None for a non-looping score.
    """

    lanes: list[Lane]
    loop_start: int | None
    loop_length: int = 0


def lanes(score: Score, track: ScoreTrack) -> TrackLanes | None:
    """Allocate notes without changing the score. Return None when track or loop limits prevent allocation."""
    notes = track.notes
    loop_start = None
    length = 0
    if score.loop is not None:
        start, end = score.loop
        length = end - start
        # Each iteration reuses its voice slots. A note cannot occupy the slot when it starts again.
        if any(note.length is None or note.length >= length for note in notes if start <= note.tick < end):
            return None

        loop_start = _loop_start(notes, start, end)
        if loop_start is None:
            return None

        loop_end = loop_start + length
        # Wrapping an intro release would run it one iteration early.
        if any(note.end is not None and note.end >= loop_end for note in notes if note.tick < loop_start):
            return None

    groups = _groups(notes)
    made: list[Lane] = []
    for envelope, gate, grouped in groups:
        split = _split(grouped, score.loop, loop_start)
        placed = _place(split, gate, envelope, loop_start, length, score.end)
        if placed is None:
            return None

        made += placed

    if not made:
        made = [Lane(gate=False, envelope=None)]
    elif made[0].gate:
        made.insert(0, Lane(gate=False, envelope=None))

    if len(made) > MAX_LANES + 1:
        return None

    return TrackLanes(made, loop_start, length)


def instruments_of(lane: Lane) -> list[InstrumentKey]:
    return [played.note.instrument for played in [*lane.intro, *lane.body]]


def _gated(note: ScoreNote) -> bool:
    return bool(note.ties) or note.sweep is not None


def _loop_start(notes: list[ScoreNote], start: int, end: int) -> int | None:
    length = end - start
    crossing = [0] * length
    blocked = [False] * length
    for note in notes:
        # A previous iteration can leave a note sounding at the candidate loop start.
        offsets = (0, -length) if start <= note.tick < end else (0,)
        for offset in offsets:
            tick = note.tick + offset
            stop = _end_of(note, end + length) + offset
            for position in range(max(tick + 1, start), min(stop, end)):
                if _gated(note):
                    blocked[position - start] = True
                else:
                    crossing[position - start] += 1

    best = None
    for offset in range(length):
        if blocked[offset]:
            continue

        if best is None or crossing[offset] < crossing[best]:
            best = offset

    return None if best is None else start + best


def _end_of(note: ScoreNote, otherwise: int) -> int:
    end = note.end
    return otherwise if end is None else end


def _groups(notes: list[ScoreNote]) -> list[tuple[NoteEnvelope | None, bool, list[ScoreNote]]]:
    counts: dict[NoteEnvelope | None, int] = {}
    for note in notes:
        counts[note.envelope] = counts.get(note.envelope, 0) + 1

    order = sorted(counts, key=lambda envelope: -counts[envelope])
    groups = []
    for envelope in order:
        of_envelope = [note for note in notes if note.envelope == envelope]
        for gate in (False, True):
            picked = [note for note in of_envelope if _gated(note) == gate]
            if picked:
                groups.append((envelope, gate, picked))

    return groups


_Split = tuple[list[tuple[int, ScoreNote]], list[tuple[int, ScoreNote]]]


def _place(
    split: _Split, gate: bool, envelope: NoteEnvelope | None, loop_start: int | None, length: int, score_end: int
) -> list[Lane] | None:
    intro, body = split
    if loop_start is not None:
        loop_end = loop_start + length
        if any(_end_of(note, loop_end) > loop_end + length for _, note in body):
            return None

    placer = _Placer(gate, envelope, loop_start, length, score_end)
    for tick, note in intro:
        if not placer.place_intro(tick, note):
            return None

    for tick, note in body:
        if not placer.place_body(tick, note):
            return None

    return placer.lanes


def _split(notes: list[ScoreNote], loop: tuple[int, int] | None, loop_start: int | None) -> _Split:
    if loop is None or loop_start is None:
        return [(note.tick, note) for note in notes], []

    start, end = loop
    length = end - start
    intro = [(note.tick, note) for note in notes if note.tick < loop_start]
    body = [(note.tick, note) for note in notes if note.tick >= loop_start]
    body += [(note.tick + length, _later(note, length)) for note in notes if start <= note.tick < loop_start]
    body.sort(key=lambda each: each[0])
    return intro, body


def _later(note: ScoreNote, length: int) -> ScoreNote:
    ties = tuple(replace(tie, tick=tie.tick + length) for tie in note.ties)
    return replace(note, tick=note.tick + length, ties=ties)


class _Placer:
    def __init__(
        self, gate: bool, envelope: NoteEnvelope | None, loop_start: int | None, length: int, score_end: int
    ) -> None:
        self.gate = gate
        self.envelope = envelope
        self.loop_start = loop_start
        self.length = length
        self.score_end = score_end
        self.lanes: list[Lane] = []

        self.spans: list[dict[int, list[tuple[int, int]]]] = []
        # Prefer the slot released longest ago to reduce interference with release tails.
        self.released: list[dict[int, int]] = []

        # Match intro notes crossing the loop start by release tick and key.
        self.across: dict[tuple[int, int], tuple[int, int]] = {}

    @property
    def slots(self) -> Iterable[int]:
        return (GATE_SLOT,) if self.gate else SLOTS

    @property
    def loop_end(self) -> int | None:
        return None if self.loop_start is None else self.loop_start + self.length

    def place_intro(self, tick: int, note: ScoreNote) -> bool:
        end = self._end(note)
        spans = [self._span(tick, end)]
        found = self._free(spans)
        if found is None:
            return False

        lane, slot = found
        self._take(lane, slot, spans, end)
        self.lanes[lane].intro.append(Played(note, slot, tick, end))
        loop_start = self.loop_start
        if loop_start is not None and end is not None and end >= loop_start:
            self.across[end, note.key] = (lane, slot)

        return True

    def place_body(self, tick: int, note: ScoreNote) -> bool:
        end = self._end(note)
        loop_end = self.loop_end
        assert loop_end is not None and self.loop_start is not None
        spans = [self._span(tick, None if end is None else min(end, loop_end))]
        partner = None
        if end is not None and end >= loop_end and not self.gate:
            wrapped = end - self.length
            partner = self.across.pop((wrapped, note.key), None)
            if partner is None:
                spans.append((self.loop_start, wrapped))

        found = partner if partner is not None else self._free(spans)
        if found is None or (partner is not None and not self._fits(*partner, spans)):
            return False

        lane, slot = found
        self._take(lane, slot, spans, end)
        self.lanes[lane].body.append(Played(note, slot, tick, end))
        return True

    def _span(self, tick: int, end: int | None) -> tuple[int, int]:
        if end is None:
            # Unreleased voices still occupy their slots after their start tick.
            until = self.loop_end if self.loop_end is not None else self.score_end
            return tick, max(tick, until)

        return tick, max(tick, end - 1) if self.gate else end

    def _end(self, note: ScoreNote) -> int | None:
        end = note.end
        if end is None and self.gate:
            end = self.loop_end if self.loop_end is not None else self.score_end
            end = max(end, note.tick + 1)

        return end

    def _free(self, spans: list[tuple[int, int]]) -> tuple[int, int] | None:
        for lane in range(len(self.lanes)):
            free = [slot for slot in self.slots if self._fits(lane, slot, spans)]
            if free:
                released = self.released[lane]
                return lane, min(free, key=lambda slot: released.get(slot, -1))

        if len(self.lanes) > MAX_LANES:
            return None

        self.lanes.append(Lane(self.gate, self.envelope))
        self.spans.append({slot: [] for slot in self.slots})
        self.released.append({})
        return len(self.lanes) - 1, next(iter(self.slots))

    def _fits(self, lane: int, slot: int, spans: list[tuple[int, int]]) -> bool:
        taken = self.spans[lane][slot]
        for first, last in spans:
            at = bisect.bisect_left(taken, (first, first))
            if at > 0 and taken[at - 1][1] >= first:
                return False

            if at < len(taken) and taken[at][0] <= last:
                return False

        return True

    def _take(self, lane: int, slot: int, spans: list[tuple[int, int]], end: int | None) -> None:
        taken = self.spans[lane][slot]
        for span in spans:
            bisect.insort(taken, span)

        if end is not None:
            self.released[lane][slot] = max(self.released[lane].get(slot, -1), end)
