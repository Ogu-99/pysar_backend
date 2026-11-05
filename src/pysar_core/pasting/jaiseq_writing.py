"""Write scored notes as JAudio1 or JAudio2 sequence code.

jaiseq_code() allocates voice lanes and schedules their settings around the score's loop. It returns None when the
score exceeds the target's limits. wave_code() builds simpler sequences that play one sample per child track.
Sound effects can inherit category settings through an EffectEntry.
"""

from collections import defaultdict
from collections.abc import Mapping
from collections.abc import Sequence as Listed
from dataclasses import dataclass, field
from typing import NamedTuple

from pysar_core.pasting.envelopes import NoteEnvelope, jai_envelope
from pysar_core.pasting.jaiseq_lanes import FIRST_LANE, GATE_SLOT, Lane, Played, TrackLanes, lanes
from pysar_core.pasting.jaiseq_syntax import MAX_KEY, Syntax
from pysar_core.pasting.scores import DEFAULTS, Change, InstrumentKey, Score, ScoreTrack, Setting
from pysar_core.sequence.commands import MIDDLE_C, Command
from pysar_core.sequence.jaiseq import Sequence
from pysar_core.sequence.jaiseq.commands import Item, Note, NoteOff, Wait
from pysar_core.sequence.jaiseq.dialect import JaiDialect
from pysar_core.sequence.jaiseq.tracks import track_number
from pysar_core.sequence.playing import DEFAULT_TEMPO, DEFAULT_TIMEBASE

MAX_TRACKS = 16
# Programs 0xF0 and above select DSP oscillators instead of bank instruments.
MAX_PROGRAM = 0xEF
HELD_WAIT = 0xFFFF


@dataclass(slots=True)
class JaiCode:
    """Hold generated code and map destination child-track paths to source track numbers."""

    sequence: Sequence
    label: str
    paths: dict[tuple[int, ...], int]
    notes: list[str] = field(default_factory=list)

    @property
    def tracks(self) -> dict[int, int]:
        return {track_number(path): number for path, number in self.paths.items()}


@dataclass(frozen=True, slots=True)
class EffectEntry:
    """Carry a category setup call and its copied commands for embedded sound effects."""

    setup: Command | None = None
    items: tuple[Item, ...] = ()


def jaiseq_code(
    score: Score,
    dialect: JaiDialect,
    label: str,
    instruments: Mapping[InstrumentKey, tuple[int, int]],
    own: Mapping[InstrumentKey, NoteEnvelope],
    *,
    effect: EffectEntry | None = None,
) -> JaiCode | None:
    """Generate code from a score without mutating it.

    Args:
        instruments: Source bank/program pair to destination bank/program pair.
        own: Instrument envelopes used to fill incomplete track overrides.
        effect: Category setup for a sound effect. None emits a standalone sequence.

    Returns:
        None when the score exceeds track or program limits. Effects also reject tempo changes.
    """
    if len(score.tracks) > MAX_TRACKS:
        return None

    if effect is not None and len(score.tempos) > 1:
        return None

    if any(not 0 <= program <= MAX_PROGRAM for _, program in instruments.values()):
        return None

    syntax = Syntax(dialect)
    notes: list[str] = []
    placed: list[tuple[int, TrackLanes]] = []
    for number in sorted(score.tracks):
        found = lanes(score, score.tracks[number])
        if found is None:
            return None

        placed.append((number, found))

    paths: dict[tuple[int, ...], int] = {}
    bodies: list[list[Item]] = []
    for index, (number, track_lanes) in enumerate(placed):
        track = score.tracks[number]
        for lane_index, lane in enumerate(track_lanes.lanes):
            writer = _LaneWriter(syntax, instruments, own, notes)
            path = (index,) if lane_index == 0 else (index, FIRST_LANE + lane_index - 1)
            settings = track if lane_index == 0 else None
            body = writer.lane(score, track_lanes, lane, settings)
            if lane_index and syntax.is_jaudio1:
                body[0:0] = syntax.lane_head()

            bodies.append(body)
            paths[path] = number

    if effect is None:
        root = _root(syntax, score, bodies, placed)
    else:
        opens = _open_tracks(syntax, bodies, placed, effect)
        root = [*opens, syntax.return_always()]

    commands: list[Item] = [*root, *(item for body in bodies for item in body)]
    if effect is not None:
        commands += effect.items

    sequence = Sequence(commands, {label: _first_command(root)}, dialect)
    return JaiCode(sequence, label, paths, list(dict.fromkeys(notes)))


def wave_code(
    dialect: JaiDialect, label: str, bank: int, notes: Listed[tuple[int, float]], *, effect: EffectEntry | None = None
) -> Sequence:
    """Build a sequence that starts one middle-C note per child track.

    Args:
        notes: Program numbers paired with pans from -1 for left to 1 for right.
        effect: Category setup for a sound effect. None emits a standalone sequence.
    """
    syntax = Syntax(dialect)
    root: list[Item] = [*syntax.timebase(DEFAULT_TIMEBASE), syntax.tempo(DEFAULT_TEMPO)]
    if effect is not None:
        root = []

    bodies: list[Item] = []
    for index, (program, pan) in enumerate(notes):
        values = dict(DEFAULTS)
        values[Setting.PAN] = pan
        body: list[Item] = [
            *syntax.settings(values, {Setting.PAN}, []),
            syntax.program(bank, program),
            syntax.gate_note(MIDDLE_C, MAX_KEY, 0, ties=False, sweeps=False),
            syntax.finish(),
        ]
        if effect is None:
            root.append(syntax.open_track(index, _first_command(body)))
        else:
            root.append(_effect_track(syntax, index, body, effect))

        bodies += body

    if effect is not None:
        root.append(syntax.return_always())
        bodies += effect.items
    else:
        waiting = Wait(1)
        root += [waiting, *syntax.children_running(), syntax.jump_while(waiting)]
        root.append(syntax.finish())

    return Sequence([*root, *bodies], {label: _first_command(root)}, dialect)


def _root(syntax: Syntax, score: Score, bodies: list[list[Item]], placed: list[tuple[int, TrackLanes]]) -> list[Item]:
    by_tick: dict[int, list[Item]] = defaultdict(list)
    first, *_ = score.tempos
    head: list[Item] = [*syntax.timebase(score.timebase), syntax.tempo(first[1])]
    head += _open_tracks(syntax, bodies, placed)
    for tick, tempo in score.tempos[1:]:
        by_tick[tick].append(syntax.tempo(tempo))

    end = _sequence_end(score)
    loop = score.loop[0] if score.loop is not None else None
    held = score.holds
    return [*head, *_timeline(syntax, by_tick, end, loop, held=held)]


def _open_tracks(
    syntax: Syntax, bodies: list[list[Item]], placed: list[tuple[int, TrackLanes]], effect: EffectEntry | None = None
) -> list[Item]:
    opens: list[Item] = []
    at = 0
    for index, (_, track_lanes) in enumerate(placed):
        body = bodies[at]
        lane_count = len(track_lanes.lanes)
        lane_heads = [_first_command(bodies[at + each]) for each in range(1, lane_count)]
        _open_lanes(syntax, body, lane_heads)
        if effect is None:
            opens.append(syntax.open_track(index, _first_command(body)))
        else:
            opens.append(_effect_track(syntax, index, body, effect))

        at += lane_count

    return opens


def _effect_track(syntax: Syntax, index: int, body: list[Item], effect: EffectEntry) -> Item:
    if effect.setup is not None:
        body.insert(0, syntax.call(effect.setup))

    return syntax.open_track(index, _first_command(body), own_values=False)


def _open_lanes(syntax: Syntax, body: list[Item], heads: list[Command]) -> None:
    opens = [syntax.open_track(FIRST_LANE + index, head, own_values=False) for index, head in enumerate(heads)]
    body[0:0] = opens


def _first_command(body: list[Item]) -> Command:
    first = body[0]
    assert isinstance(first, Command)
    return first


def _sequence_end(score: Score) -> int:
    if score.loop is not None:
        return score.loop[1]

    ends = [note.end for track in score.tracks.values() for note in track.notes if note.end is not None]
    return max([score.end, *ends])


def _timeline(
    syntax: Syntax, by_tick: Mapping[int, list[Item]], end: int, loop_start: int | None, *, held: bool = False
) -> list[Item]:
    items: list[Item] = []

    # Events at the loop end belong to the next iteration.
    ticks = sorted(tick for tick in by_tick if tick < end or (loop_start is None and tick == end))
    if loop_start is not None and loop_start not in ticks:
        ticks = sorted([*ticks, loop_start])

    target: Command | None = None
    now = 0
    for tick in ticks:
        items += syntax.wait(tick - now)
        now = max(now, tick)
        if tick == loop_start:
            target = syntax.nop()
            items.append(target)

        for item in by_tick.get(tick, []):
            items.append(item)

            if isinstance(item, Note) and item.voice == GATE_SLOT and item.length:
                now += item.length

    items += syntax.wait(end - now)
    if target is not None:
        items.append(syntax.jump(target))
    elif held:
        waiting = Wait(HELD_WAIT)
        items += [waiting, syntax.jump(waiting)]
    else:
        items.append(syntax.finish())

    return items


class _LaneWriter:
    def __init__(
        self,
        syntax: Syntax,
        instruments: Mapping[InstrumentKey, tuple[int, int]],
        own: Mapping[InstrumentKey, NoteEnvelope],
        notes: list[str],
    ) -> None:
        self.syntax = syntax
        self.instruments = instruments
        self.own = own
        self.notes = notes

        self.offs: dict[int, list[Item]] = defaultdict(list)
        self.settings: dict[int, list[Item]] = defaultdict(list)
        self.ons: dict[int, list[Item]] = defaultdict(list)
        self.program: tuple[int, int] | None = None

    def lane(self, score: Score, track_lanes: TrackLanes, lane: Lane, settings: ScoreTrack | None) -> list[Item]:
        loop_start = track_lanes.loop_start
        loop_end = None
        if loop_start is not None:
            loop_end = loop_start + track_lanes.loop_length

        if lane.envelope is not None:
            self._envelope(lane)

        if settings is not None:
            self._changes(settings.changes, score.loop, loop_start, loop_end)

        played = [*lane.intro, *lane.body]
        if lane.gate:
            self._gate_notes(played)
        else:
            self._slot_notes(played, loop_start, loop_end)

        # Restore the starting program after the previous iteration changed it.
        if loop_start is not None and lane.body:
            first = lane.body[0].note.instrument
            self.settings[loop_start].append(self._program(first))

        merged: dict[int, list[Item]] = defaultdict(list)
        for each in (self.offs, self.settings, self.ons):
            for tick, items in each.items():
                merged[tick] += items

        end = loop_end if loop_end is not None else _sequence_end(score)
        held = score.holds
        return _timeline(self.syntax, merged, end, loop_start, held=held)

    def _envelope(self, lane: Lane) -> None:
        envelope = lane.envelope
        assert envelope is not None
        first = next(iter([*lane.intro, *lane.body]), None)
        own = NoteEnvelope()
        if first is not None:
            own = self.own.get(first.note.instrument, NoteEnvelope())

        self.settings[0].append(self.syntax.adsr(jai_envelope(envelope, own)))

    def _changes(
        self, changes: list[Change], loop: tuple[int, int] | None, loop_start: int | None, loop_end: int | None
    ) -> None:
        values = dict(DEFAULTS)
        by_tick: dict[int, dict[Setting, float]] = defaultdict(dict)
        for change in changes:
            by_tick[change.tick][change.setting] = change.value

        if loop is not None and loop_start is not None and loop_end is not None:
            length = loop[1] - loop[0]
            for change in changes:
                if loop[0] <= change.tick < loop_start:
                    by_tick[change.tick + length][change.setting] = change.value

            at_start = dict(DEFAULTS)
            for change in changes:
                if change.tick <= loop_start:
                    at_start[change.setting] = change.value

            by_tick[loop_start] = {**at_start, **by_tick.get(loop_start, {})}

        for tick in sorted(by_tick):
            changed = by_tick[tick]
            values.update(changed)
            self.settings[tick] += self.syntax.settings(values, set(changed), self.notes)

    def _program(self, instrument: InstrumentKey) -> Item:
        bank, program = self.instruments[instrument]
        self.program = (bank, program)
        return self.syntax.program(bank, program)

    def _slot_notes(self, played: list[Played], loop_start: int | None, loop_end: int | None) -> None:
        for note in sorted(played, key=lambda each: each.tick):
            self._program_for(note)
            key = min(max(note.note.key, 0), MAX_KEY)
            velocity = _velocity(note.note.velocity)
            self.ons[note.tick].append(self.syntax.voice_note(key, note.slot, velocity))
            end = note.end
            if end is None:
                continue

            # The matching voice slot stays occupied until this release in the next iteration.
            if loop_start is not None and loop_end is not None and end >= loop_end:
                end -= loop_end - loop_start

            off = self.syntax.note_off(note.slot)
            if end == note.tick:
                self.ons[end].append(off)
            elif not any(_same_off(each, off) for each in self.offs[end]):
                self.offs[end].append(off)

    def _program_for(self, note: Played) -> None:
        wanted = self.instruments[note.note.instrument]
        if wanted != self.program:
            self.ons[note.tick].append(self._program(note.note.instrument))

    def _gate_notes(self, played: list[Played]) -> None:
        for note in sorted(played, key=lambda each: each.tick):
            self._program_for(note)
            previous_key: int | None = None
            segments = _segments(note, split_first_tick=not self.syntax.is_jaudio1)
            for index, (tick, key, velocity, sweep, ticks) in enumerate(segments):
                if sweep is not None:
                    start_key = min(max(round(key + sweep), 0), MAX_KEY)
                    if start_key != previous_key:
                        self.ons[tick].append(self.syntax.last_note(start_key))

                ties = index + 1 < len(segments)
                gate = self.syntax.gate_note(key, velocity, ticks, ties=ties, sweeps=sweep is not None)
                self.ons[tick].append(gate)
                previous_key = key


class _Segment(NamedTuple):
    tick: int
    key: int
    velocity: int
    sweep: float | None
    ticks: int


def _segments(note: Played, *, split_first_tick: bool) -> list[_Segment]:
    score_note = note.note
    end = note.end if note.end is not None else note.tick + 1
    starts = [
        (note.tick, score_note.key, score_note.velocity, score_note.sweep),
        *((tie.tick, tie.key, tie.velocity, tie.sweep) for tie in score_note.ties),
    ]
    segments: list[_Segment] = []
    swept = False
    for index, (tick, key, velocity, sweep) in enumerate(starts):
        until = starts[index + 1][0] if index + 1 < len(starts) else end
        key = min(max(key, 0), MAX_KEY)
        velocity = _velocity(velocity)
        length = max(until - tick, 1)
        split = 0
        if sweep is not None and 0 < sweep.ticks < length:
            split = sweep.ticks
        elif split_first_tick and tick == 0 and length > 1:
            split = 1

        semitones = None if sweep is None else sweep.semitones
        if semitones is None and swept:
            semitones = 0.0

        swept = swept or semitones is not None
        rest = 0.0 if swept else None
        if split:
            segments.append(_Segment(tick, key, velocity, semitones, split))
            segments.append(_Segment(tick + split, key, velocity, rest, length - split))
        else:
            segments.append(_Segment(tick, key, velocity, semitones, length))

    return segments


def _same_off(item: Item, off: NoteOff) -> bool:
    return isinstance(item, NoteOff) and item.voice == off.voice


def _velocity(velocity: int) -> int:
    return min(max(velocity, 0), MAX_KEY)
