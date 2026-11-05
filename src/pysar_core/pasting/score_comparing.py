"""Compare a converted sequence's playback with its source score.

differences() maps destination tracks and instruments back to the source. It checks note events and track settings
within encoding tolerances. Note lengths count only when both sequences release the note explicitly. Tied note lengths
and LFO settings are excluded because their behavior depends on the target engine.
"""

import math
from collections.abc import Collection, Mapping
from dataclasses import dataclass

from pysar_core.pasting.scores import DEFAULTS, Change, InstrumentKey, Score, ScoreNote, ScoreTrack, Setting
from pysar_core.sequence.jaiseq.clock import SUBFRAME_SECONDS

TOLERANCES = {
    Setting.VOLUME: 0.02,
    Setting.PAN: 1 / 64,
    Setting.PITCH: 0.1,
    Setting.SURROUND: 1 / 127,
    Setting.FX_SEND: 1 / 127,
}
RELATIVE = frozenset({Setting.VOLUME})
# SEQ volume quantization cannot distinguish amplitudes below -80 dB.
QUIET = 1e-4
LENGTH_TICKS = 1
# Gate-note releases can differ by two DSP subframes after conversion.
LENGTH_SUBFRAMES = 2
SECONDS_PER_MINUTE = 60
TEMPO_SHARE = 0.005
MOST_DIFFERENCES = 20


@dataclass(frozen=True, slots=True)
class _Played:
    tick: int
    key: int
    velocity: int
    instrument: InstrumentKey


def differences(
    expected: Score,
    actual: Score,
    *,
    tracks: Mapping[int, int],
    instruments: Mapping[InstrumentKey, InstrumentKey],
    left_out: Collection[Setting] = (),
) -> list[str]:
    """List playback differences within the supported encoding tolerances.

    Args:
        tracks: Destination track number to source track number. Several tracks may map to one source track.
        instruments: Destination bank/program pair to source bank/program pair.
        left_out: Unsupported destination controls excluded from comparison.

    Returns:
        At most MOST_DIFFERENCES diagnostics. An empty list means the checked playback features match.
    """
    found: list[str] = []
    found += _tempo_differences(expected, actual)
    found += _loop_differences(expected, actual)
    grouped: dict[int, list[ScoreTrack]] = {}
    for number, track in actual.tracks.items():
        old = tracks.get(number)
        if old is None:
            found.append(f"destination track {number} has no source track mapping")
            continue

        grouped.setdefault(old, []).append(track)

    for number, track in expected.tracks.items():
        played = grouped.get(number, [])
        apart = _length_tolerance(expected)
        found += _note_differences(number, track, played, instruments, apart)
        for each in played:
            found += _setting_differences(number, track, each, left_out)

    return found[:MOST_DIFFERENCES]


def plays_alike(
    expected: Score, actual: Score, *, tracks: Mapping[int, int], instruments: Mapping[InstrumentKey, InstrumentKey]
) -> bool:
    """Check whether mapped playback agrees within the conversion tolerances."""
    return not differences(expected, actual, tracks=tracks, instruments=instruments)


def _tempo_differences(expected: Score, actual: Score) -> list[str]:
    same_timebase = expected.timebase == actual.timebase
    old = _rates(expected)
    new = _rates(actual)
    ticks = sorted({tick for tick, _ in old} | {tick for tick, _ in new})
    found = []
    for tick in ticks:
        first, second = _rate_at(old, tick), _rate_at(new, tick)
        apart = abs(first - second)
        if (same_timebase and apart) or apart > TEMPO_SHARE * first:
            found.append(f"tempo at tick {tick} is {second} ticks per minute, expected {first}")

    return found


def _rates(score: Score) -> list[tuple[int, int]]:
    return [(tick, tempo * score.timebase) for tick, tempo in score.tempos]


def _rate_at(rates: list[tuple[int, int]], tick: int) -> int:
    rate = rates[0][1]
    for start, value in rates:
        if start > tick:
            break

        rate = value

    return rate


def _loop_differences(expected: Score, actual: Score) -> list[str]:
    """Allow a silent wait loop when the source leaves voices sounding after execution ends."""
    if expected.loop is None and (actual.loop is None or expected.holds):
        return []

    if expected.loop is None or actual.loop is None:
        return [f"loop bounds are {actual.loop!r}, expected {expected.loop!r}"]

    old_length = expected.loop[1] - expected.loop[0]
    new_length = actual.loop[1] - actual.loop[0]
    if old_length != new_length:
        return [f"loop length is {new_length} ticks, expected {old_length}"]

    return []


def _note_differences(
    number: int,
    track: ScoreTrack,
    played: list[ScoreTrack],
    instruments: Mapping[InstrumentKey, InstrumentKey],
    apart: int,
) -> list[str]:
    old = _notes(track.notes, None)
    new = _notes([note for each in played for note in each.notes], instruments)
    for key in old.keys() | new.keys():
        expected, actual = old.get(key, []), new.get(key, [])
        if len(expected) != len(actual):
            which = "misses" if len(expected) > len(actual) else "adds"
            return [
                f"track {number} {which} key {key.key} at tick {key.tick} "
                f"with velocity {key.velocity} and instrument {key.instrument!r}"
            ]

    found = []
    for key, lengths in old.items():
        lengths_played = sorted(new[key], key=_order)
        for length, played_length in zip(sorted(lengths, key=_order), lengths_played, strict=True):
            if not _lengths_alike(length, played_length, apart):
                found.append(
                    f"track {number} key {key.key} at tick {key.tick} lasts {played_length} ticks, expected {length}"
                )

    return found


def _notes(
    notes: list[ScoreNote], instruments: Mapping[InstrumentKey, InstrumentKey] | None
) -> dict[_Played, list[int | None]]:
    """Group note lengths by playback identity. Tied voices and natural endings have no comparable length."""
    found: dict[_Played, list[int | None]] = {}
    for note in notes:
        instrument = note.instrument
        if instruments is not None:
            instrument = instruments.get(instrument, instrument)

        played = _Played(note.tick, note.key, note.velocity, instrument)
        counted = note.released and not note.ties
        found.setdefault(played, []).append(note.length if counted else None)
        for tick, key, velocity in note.ties_starts():
            found.setdefault(_Played(tick, key, velocity, instrument), []).append(None)

    return found


def _order(length: int | None) -> int:
    return -1 if length is None else length


def _lengths_alike(first: int | None, second: int | None, apart: int) -> bool:
    if first is None or second is None:
        return True

    return abs(first - second) <= apart


def _length_tolerance(score: Score) -> int:
    fastest = max(tempo for _, tempo in score.tempos)
    per_second = fastest * score.timebase / SECONDS_PER_MINUTE
    return LENGTH_TICKS + math.ceil(per_second * SUBFRAME_SECONDS * LENGTH_SUBFRAMES)


def _setting_differences(
    number: int, expected: ScoreTrack, actual: ScoreTrack, left_out: Collection[Setting]
) -> list[str]:
    found = []
    for setting, tolerance in TOLERANCES.items():
        if setting in left_out:
            continue

        old = _timeline(expected.changes, setting)
        new = _timeline(actual.changes, setting)
        for tick in sorted({tick for tick, _ in old} | {tick for tick, _ in new}):
            first, second = _value_at(old, tick, setting), _value_at(new, tick, setting)
            if not _alike(setting, first, second, tolerance):
                what = setting.name.lower()
                found.append(f"track {number} {what} at tick {tick} is {second!r}, expected {first!r}")
                break

    return found


def _timeline(changes: list[Change], setting: Setting) -> list[tuple[int, float]]:
    return [(change.tick, change.value) for change in changes if change.setting is setting]


def _value_at(timeline: list[tuple[int, float]], tick: int, setting: Setting) -> float:
    value = DEFAULTS[setting]
    for start, each in timeline:
        if start > tick:
            break

        value = each

    return value


def _alike(setting: Setting, first: float, second: float, tolerance: float) -> bool:
    apart = abs(first - second)
    if setting in RELATIVE:
        return apart <= tolerance * max(abs(first), abs(second)) + QUIET

    return apart <= tolerance + 1e-9
