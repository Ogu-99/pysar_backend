"""Move score events onto another sequence clock.

retimed() rounds event times to ticks at a fixed tempo and timebase. JAudio1 sound effects use this to match their
parent engine track. largest_shift() measures the rounding error in seconds. shifted() delays the entire score.
"""

from bisect import bisect_right
from collections.abc import Callable
from dataclasses import replace

from pysar_core.pasting.scores import Change, Score, ScoreNote, ScoreSweep, ScoreTrack, Tie

SECONDS_PER_MINUTE = 60


class _Clock:
    """Convert source ticks to seconds across tempo changes."""

    def __init__(self, score: Score) -> None:
        self.timebase = score.timebase
        self.starts = [tick for tick, _ in score.tempos]
        self.tempos = [tempo for _, tempo in score.tempos]

        self.times = [0.0]
        for index in range(1, len(self.starts)):
            ticks = self.starts[index] - self.starts[index - 1]
            self.times.append(self.times[-1] + self._seconds(ticks, index - 1))

    def _seconds(self, ticks: int, index: int) -> float:
        rate = self.tempos[index] * self.timebase / SECONDS_PER_MINUTE
        return ticks / rate if rate > 0 else 0.0

    def time(self, tick: int) -> float:
        index = max(bisect_right(self.starts, tick) - 1, 0)
        return self.times[index] + self._seconds(tick - self.starts[index], index)


def retimed(score: Score, tempo: int, timebase: int) -> Score:
    """Copy a score onto a fixed clock and round event times to the nearest tick."""
    clock = _Clock(score)
    rate = tempo * timebase / SECONDS_PER_MINUTE

    def at(tick: int) -> int:
        return round(clock.time(tick) * rate)

    return _mapped(score, at, timebase, [(0, tempo)])


def shifted(score: Score, ticks: int) -> Score:
    """Copy a score with every event delayed by ticks."""
    tempos = [(0, score.tempos[0][1])]
    tempos += [(tick + ticks, tempo) for tick, tempo in score.tempos[1:]]
    return _mapped(score, lambda tick: tick + ticks, score.timebase, tempos)


def _mapped(score: Score, at: Callable[[int], int], timebase: int, tempos: list[tuple[int, int]]) -> Score:
    tracks = {}
    for number, track in score.tracks.items():
        notes = [_note(note, at) for note in track.notes]
        changes = [replace(change, tick=at(change.tick)) for change in track.changes]
        tracks[number] = ScoreTrack(notes, _last_of_each(changes))

    loop = None if score.loop is None else (at(score.loop[0]), at(score.loop[1]))
    return replace(
        score, timebase=timebase, tempos=tempos, tracks=tracks, loop=loop, end=at(score.end), notes=list(score.notes)
    )


def largest_shift(score: Score, tempo: int, timebase: int) -> float:
    """Return the largest note or tie timing error after retiming in seconds."""
    clock = _Clock(score)
    rate = tempo * timebase / SECONDS_PER_MINUTE
    if rate <= 0:
        return 0.0

    shifts = [
        abs(round(clock.time(tick) * rate) / rate - clock.time(tick))
        for track in score.tracks.values()
        for note in track.notes
        for tick in (note.tick, *(tie.tick for tie in note.ties))
    ]
    return max(shifts, default=0.0)


def _note(note: ScoreNote, at: Callable[[int], int]) -> ScoreNote:
    start = at(note.tick)
    length = None if note.length is None else at(note.tick + note.length) - start
    sweep = None
    if note.sweep is not None:
        ticks = at(note.tick + note.sweep.ticks) - start
        sweep = ScoreSweep(note.sweep.semitones, ticks) if ticks else None

    ties = tuple(_tie(tie, at) for tie in note.ties)
    return replace(note, tick=start, length=length, sweep=sweep, ties=ties)


def _tie(tie: Tie, at: Callable[[int], int]) -> Tie:
    sweep = None
    if tie.sweep is not None:
        ticks = at(tie.tick + tie.sweep.ticks) - at(tie.tick)
        sweep = ScoreSweep(tie.sweep.semitones, ticks) if ticks else None

    return replace(tie, tick=at(tie.tick), sweep=sweep)


def _last_of_each(changes: list[Change]) -> list[Change]:
    last: dict[tuple[int, object], Change] = {}
    for change in changes:
        last[change.tick, change.setting] = change

    return sorted(last.values(), key=lambda change: change.tick)
