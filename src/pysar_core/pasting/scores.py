"""Represent sequence playback in units shared by SEQ and JaiSeq.

score_of() transcribes a performance into timed notes and track settings. Porting uses this score to write another
sequence language. Ticks retain the source timebase. Volumes use linear amplitude and pitches use semitones.

The score records one observed playback. Random choices and game-controlled variables keep their observed values.
"""

import enum
import math
from collections import defaultdict
from dataclasses import dataclass, field, replace

from pysar_core.pasting.envelopes import NoteEnvelope, seq_envelope
from pysar_core.sequence.events import (
    JAI_ONE,
    Event,
    NoteOff,
    NoteOn,
    PlayerChange,
    PlayerParameter,
    TrackChange,
    TrackParameter,
)
from pysar_core.sequence.jaiseq.clock import SUBFRAME_SECONDS, ticks_per_subframe
from pysar_core.sequence.loops import Loop
from pysar_core.sequence.playing import DEFAULT_TEMPO, DEFAULT_TIMEBASE, Performance

SEQ_MAX = 127
SEQ_PAN_RANGE = 63
SEQ_BEND_FULL = 128
SEQ_MOD_DEPTH_FULL = 128
# SEQ LFO speed uses 0.390625 Hz steps and its delay uses 5 ms steps.
SEQ_MOD_SPEED_STEP = 0.390625
SEQ_MOD_DELAY_SECONDS = 0.005
SEQ_VOLUME_LFO_DECIBELS = 6.0
SEQ_MOD_PITCH = 0
SEQ_MOD_VOLUME = 1
SEQ_DEFAULTS = {
    TrackParameter.VOLUME: SEQ_MAX,
    TrackParameter.VOLUME2: SEQ_MAX,
    TrackParameter.PAN: 0,
    TrackParameter.SURROUND_PAN: 0,
    TrackParameter.PITCH_BEND: 0,
    TrackParameter.BEND_RANGE: 2,
    TrackParameter.FX_SEND_A: 0,
    TrackParameter.MOD_DEPTH: 0,
    TrackParameter.MOD_SPEED: 16,
    TrackParameter.MOD_RANGE: 1,
    TrackParameter.MOD_TYPE: SEQ_MOD_PITCH,
    TrackParameter.MOD_DELAY: 0,
}
SEMITONES_PER_OCTAVE = 12
# At rate 1.0 the oscillator advances one of 72 steps per DSP subframe.
JAI_LFO_STEPS = 72
JAI_LFO_HERTZ = 1 / (SUBFRAME_SECONDS * JAI_LFO_STEPS)
DEFAULT_LFO_HERTZ = 16 * SEQ_MOD_SPEED_STEP


class Language(enum.Enum):
    """Identify the source or destination sequence language."""

    SEQ = "SEQ"
    JAUDIO2 = "JAudio2"
    JAUDIO1 = "JAudio1"


class Setting(enum.Enum):
    """Identify a track control in score units.

    Volume is linear amplitude. Pan runs from -1 for left to 1 for right. Pitch and vibrato depth use semitones.
    Surround and effect send run from 0 to 1. Tremolo depth is a volume fraction.
    LFO rates use Hz and delays use seconds.
    """

    VOLUME = enum.auto()
    PAN = enum.auto()
    PITCH = enum.auto()
    SURROUND = enum.auto()
    FX_SEND = enum.auto()
    VIBRATO_DEPTH = enum.auto()
    VIBRATO_RATE = enum.auto()
    VIBRATO_DELAY = enum.auto()
    TREMOLO_DEPTH = enum.auto()
    TREMOLO_RATE = enum.auto()
    TREMOLO_DELAY = enum.auto()


DEFAULTS = {
    Setting.VOLUME: 1.0,
    Setting.PAN: 0.0,
    Setting.PITCH: 0.0,
    Setting.SURROUND: 0.0,
    Setting.FX_SEND: 0.0,
    Setting.VIBRATO_DEPTH: 0.0,
    Setting.VIBRATO_RATE: DEFAULT_LFO_HERTZ,
    Setting.VIBRATO_DELAY: 0.0,
    Setting.TREMOLO_DEPTH: 0.0,
    Setting.TREMOLO_RATE: DEFAULT_LFO_HERTZ,
    Setting.TREMOLO_DELAY: 0.0,
}
LFO_SETTINGS = {
    Setting.VIBRATO_RATE: Setting.VIBRATO_DEPTH,
    Setting.VIBRATO_DELAY: Setting.VIBRATO_DEPTH,
    Setting.TREMOLO_RATE: Setting.TREMOLO_DEPTH,
    Setting.TREMOLO_DELAY: Setting.TREMOLO_DEPTH,
}
InstrumentKey = tuple[int, int]


@dataclass(frozen=True, slots=True)
class Tie:
    """Change the pitch or velocity of an existing voice at a score tick."""

    tick: int
    key: int
    velocity: int
    sweep: "ScoreSweep | None" = None


@dataclass(frozen=True, slots=True)
class ScoreSweep:
    """Describe the initial pitch offset in semitones and its duration in ticks."""

    semitones: float
    ticks: int


@dataclass(frozen=True, slots=True)
class ScoreNote:
    """Record one voice from its initial note through any ties.

    length is measured in ticks. None means the sequence never releases the note. pan adds to the track's pan.
    released distinguishes explicit release commands from natural sample endings. held marks voices still sounding
    when sequence execution ends.
    """

    tick: int
    key: int
    velocity: int
    length: int | None
    instrument: InstrumentKey
    pan: float = 0.0
    envelope: NoteEnvelope | None = None
    sweep: ScoreSweep | None = None
    ties: tuple[Tie, ...] = ()
    released: bool = False
    held: bool = False

    @property
    def end(self) -> int | None:
        """Return the release tick or None when the sequence does not release the note."""
        return None if self.length is None else self.tick + self.length

    def ties_starts(self) -> list[tuple[int, int, int]]:
        """Return each tie change as a tick with its key and velocity."""
        return [(tie.tick, tie.key, tie.velocity) for tie in self.ties]


@dataclass(frozen=True, slots=True)
class Change:
    """Set a track control from a specific tick onward."""

    tick: int
    setting: Setting
    value: float


@dataclass(slots=True)
class ScoreTrack:
    notes: list[ScoreNote] = field(default_factory=list)
    changes: list[Change] = field(default_factory=list)


@dataclass(slots=True)
class Score:
    """Store a sequence performance using the source's tick clock.

    Tempos begin at tick zero. Track keys retain source track numbers. loop contains its start and exclusive end tick.
    None means no repeating loop was detected. notes records conversion warnings.
    """

    timebase: int = DEFAULT_TIMEBASE
    tempos: list[tuple[int, int]] = field(default_factory=lambda: [(0, DEFAULT_TEMPO)])
    tracks: dict[int, ScoreTrack] = field(default_factory=dict)
    loop: tuple[int, int] | None = None
    end: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def holds(self) -> bool:
        """Report whether any voice continues after the sequence ends."""
        return any(note.held for track in self.tracks.values() for note in track.notes)

    @property
    def instruments(self) -> list[InstrumentKey]:
        """List distinct instruments in note order within ascending track numbers."""
        found: dict[InstrumentKey, None] = {}
        for number in sorted(self.tracks):
            for note in self.tracks[number].notes:
                found.setdefault(note.instrument, None)

        return list(found)


def score_of(performance: Performance, language: Language, *, loop: tuple[int, int] | None = None) -> Score:
    """Transcribe observed playback into a score.

    Args:
        loop: Override detected loop bounds in source ticks. None uses the performance's detected loop.

    Returns:
        A score containing the intro and one loop iteration. Notes may extend past the loop end.
    """
    events = performance.events
    score = Score(timebase=_first(events, PlayerParameter.TIMEBASE, DEFAULT_TIMEBASE))
    score.tempos = _tempos(events)
    end = max((event.tick for event in events), default=0)
    if performance.loop is not None:
        score.loop = loop or loop_bounds(events, performance.loop)
        end = score.loop[1]

    score.end = end
    voices = _Voices(score, language, {note.voice for note in performance.held})
    settings = _SeqSettings(score) if language is Language.SEQ else None
    for event in events:
        match event:
            case NoteOn():
                if settings is not None:
                    settings.note_on(event)

                voices.note_on(event)
            case NoteOff():
                voices.note_off(event)
            case TrackChange() if settings is not None:
                settings.change(event)
            case TrackChange():
                _jai_change(score, event, language)
            case PlayerChange(parameter=PlayerParameter.MAIN_VOLUME) if settings:
                settings.main_volume(event)

    voices.finish()
    _trimmed(score)
    return score


def loop_bounds(events: list[Event], loop: Loop) -> tuple[int, int]:
    """Find the earliest matching bounds for a detected loop.

    Commands before the reported loop can repeat too. Note endings at the first tick are ignored because they can belong
    to the intro.
    """
    starting, ending = _by_tick(events)
    start, length = loop.start_tick, loop.ticks
    while start > 0:
        before = start - 1
        repeats = (
            starting[before] == starting[before + length]
            and starting[start] == starting[start + length]
            and ending[start] == ending[start + length]
        )
        if not repeats:
            break

        start = before

    return start, start + length


def _by_tick(events: list[Event]) -> tuple[dict[int, list[object]], dict[int, list[object]]]:
    starting: dict[int, list[object]] = defaultdict(list)
    ending: dict[int, list[object]] = defaultdict(list)
    tracks: dict[int, tuple[int, int]] = {}
    for event in events:
        if isinstance(event, NoteOn):
            tracks[event.voice] = (event.track, event.key)
            starting[event.tick].append(replace(event, tick=0, time=0.0, voice=0))
        elif isinstance(event, NoteOff):
            ending[event.tick].append((tracks.get(event.voice), event.immediate))
        elif isinstance(event, TrackChange | PlayerChange):
            starting[event.tick].append(replace(event, tick=0, time=0.0))

    return starting, ending


def _first(events: list[Event], parameter: PlayerParameter, default: int) -> int:
    values = [
        event.value
        for event in events
        if isinstance(event, PlayerChange) and event.tick == 0 and event.parameter is parameter
    ]
    return values[-1] if values else default


def _tempos(events: list[Event]) -> list[tuple[int, int]]:
    tempos: dict[int, int] = {0: DEFAULT_TEMPO}
    for event in events:
        if isinstance(event, PlayerChange) and event.parameter is PlayerParameter.TEMPO:
            tempos[event.tick] = event.value

    changes: list[tuple[int, int]] = []
    for tick, tempo in sorted(tempos.items()):
        if not changes or changes[-1][1] != tempo:
            changes.append((tick, tempo))

    return changes


@dataclass(slots=True)
class _Sounding:
    track: int
    note: ScoreNote
    ties: list[Tie] = field(default_factory=list)


class _Voices:
    def __init__(self, score: Score, language: Language, held: set[int]) -> None:
        self.score = score
        self.language = language

        self.held = held
        self.sounding: dict[int, _Sounding] = {}

    def note_on(self, event: NoteOn) -> None:
        sweep = _sweep(self.score, event)
        sounding = self.sounding.get(event.voice)
        if event.continues and sounding is not None:
            last = sounding.ties[-1] if sounding.ties else sounding.note
            same = (last.key, last.velocity) == (event.key, event.velocity)
            if not same or sweep is not None:
                sounding.ties.append(Tie(event.tick, event.key, event.velocity, sweep))

            return

        if sounding is not None:
            self._end(event.voice, event.tick)

        note = ScoreNote(
            tick=event.tick,
            key=event.key,
            velocity=event.velocity,
            # JAudio1 zero-length gates remain held until another command releases them.
            length=event.length or None,
            instrument=(event.bank, event.program),
            pan=_note_pan(event, self.language),
            envelope=_envelope(event, self.language),
            sweep=sweep,
        )
        self.sounding[event.voice] = _Sounding(event.track, note)

    def note_off(self, event: NoteOff) -> None:
        if event.voice in self.sounding:
            self._end(event.voice, event.tick)

    def finish(self) -> None:
        for voice in list(self.sounding):
            self._end(voice, None)

    def _end(self, voice: int, tick: int | None) -> None:
        sounding = self.sounding.pop(voice)
        note = sounding.note
        length = note.length if tick is None else tick - note.tick
        ties = tuple(sounding.ties)
        released = tick is not None
        held = not released and voice in self.held
        ended = replace(note, length=length, ties=ties, released=released, held=held)
        track = self.score.tracks.setdefault(sounding.track, ScoreTrack())
        track.notes.append(ended)


def _sweep(score: Score, event: NoteOn) -> ScoreSweep | None:
    sweep = event.sweep

    if sweep is None or not sweep.semitones or not sweep.length:
        return None

    ticks = sweep.length
    if sweep.in_subframes:
        tempo = _tempo_at(score, event.tick)
        ticks = round(sweep.length * ticks_per_subframe(tempo, score.timebase))
    elif sweep.in_milliseconds:
        tempo = _tempo_at(score, event.tick)
        seconds = sweep.length / 1000
        ticks = round(seconds * tempo * score.timebase / 60)

    return ScoreSweep(sweep.semitones, ticks)


def _tempo_at(score: Score, tick: int) -> int:
    tempo = DEFAULT_TEMPO
    for start, value in score.tempos:
        if start > tick:
            break

        tempo = value

    return tempo


def _note_pan(event: NoteOn, language: Language) -> float:
    if language is not Language.SEQ:
        return 0.0

    return max(-1.0, min(1.0, event.initial_pan / SEQ_PAN_RANGE))


def _envelope(event: NoteOn, language: Language) -> NoteEnvelope | None:
    """Read per-note envelope overrides. Missing parts inherit the instrument envelope."""
    parts = (event.attack, event.hold, event.decay, event.sustain, event.release)
    if all(part is None for part in parts):
        return None

    if language is Language.SEQ:
        return NoteEnvelope(*parts)

    return seq_envelope(*parts)


class _SeqSettings:
    def __init__(self, score: Score) -> None:
        self.score = score

        self.values: dict[int, dict[TrackParameter, int]] = {}
        self.main = SEQ_MAX

    def change(self, event: TrackChange) -> None:
        if event.lfo:
            return

        values = self.values.setdefault(event.track, dict(SEQ_DEFAULTS))
        values[event.parameter] = event.value
        self._report(event.tick, event.track)

    def note_on(self, event: NoteOn) -> None:
        if event.track not in self.values:
            self._report(event.tick, event.track)

    def main_volume(self, event: PlayerChange) -> None:
        self.main = event.value
        for track in self.values:
            self._report(event.tick, track)

    def _report(self, tick: int, track: int) -> None:
        values = self.values.setdefault(track, dict(SEQ_DEFAULTS))
        changes = self.score.tracks.setdefault(track, ScoreTrack()).changes
        for setting, value in _seq_values(values, self.main).items():
            changes.append(Change(tick, setting, value))


def _seq_values(values: dict[TrackParameter, int], main: int) -> dict[Setting, float]:
    def share(parameter: TrackParameter) -> float:
        return max(0, values[parameter]) / SEQ_MAX

    volume = (share(TrackParameter.VOLUME) * share(TrackParameter.VOLUME2)) ** 2
    pan = max(-1.0, min(1.0, values[TrackParameter.PAN] / SEQ_PAN_RANGE))
    bend = values[TrackParameter.PITCH_BEND] / SEQ_BEND_FULL
    found = {
        Setting.VOLUME: volume * (max(0, main) / SEQ_MAX) ** 2,
        Setting.PAN: pan,
        Setting.PITCH: bend * values[TrackParameter.BEND_RANGE],
        Setting.SURROUND: share(TrackParameter.SURROUND_PAN),
        Setting.FX_SEND: share(TrackParameter.FX_SEND_A),
        Setting.VIBRATO_DEPTH: 0.0,
        Setting.TREMOLO_DEPTH: 0.0,
    }
    depth = values[TrackParameter.MOD_DEPTH] / SEQ_MOD_DEPTH_FULL
    depth *= values[TrackParameter.MOD_RANGE]
    rate = values[TrackParameter.MOD_SPEED] * SEQ_MOD_SPEED_STEP
    delay = values[TrackParameter.MOD_DELAY] * SEQ_MOD_DELAY_SECONDS
    kind = values[TrackParameter.MOD_TYPE]
    if kind == SEQ_MOD_PITCH:
        found[Setting.VIBRATO_DEPTH] = depth
        found[Setting.VIBRATO_RATE] = rate
        found[Setting.VIBRATO_DELAY] = delay
    elif kind == SEQ_MOD_VOLUME:
        decibels = depth * SEQ_VOLUME_LFO_DECIBELS
        found[Setting.TREMOLO_DEPTH] = 1 - 10 ** (-decibels / 20)
        found[Setting.TREMOLO_RATE] = rate
        found[Setting.TREMOLO_DELAY] = delay

    return found


def _jai_change(score: Score, event: TrackChange, language: Language) -> None:
    """Normalize JAudio1 semitone bends and JAudio2 octave bends into score settings."""
    value = event.value / JAI_ONE
    parameter = event.parameter
    setting: Setting | None = None
    if parameter is TrackParameter.JAI_VOLUME:
        setting = Setting.VOLUME
    elif parameter is TrackParameter.JAI_PAN:
        setting, value = Setting.PAN, 2 * value - 1
    elif parameter is TrackParameter.JAI_PITCH and language is Language.JAUDIO2:
        setting, value = Setting.PITCH, value * SEMITONES_PER_OCTAVE
    elif parameter is TrackParameter.JAI_BEND and language is Language.JAUDIO1:
        setting = Setting.PITCH
    elif parameter is TrackParameter.JAI_FX_MIX:
        setting = Setting.FX_SEND
    elif parameter is TrackParameter.JAI_DOLBY:
        setting = Setting.SURROUND
    elif parameter is TrackParameter.JAI_VIBRATO_DEPTH:
        setting, value = Setting.VIBRATO_DEPTH, value * SEMITONES_PER_OCTAVE
    elif parameter is TrackParameter.JAI_VIBRATO_RATE:
        setting, value = Setting.VIBRATO_RATE, value * JAI_LFO_HERTZ
    elif parameter is TrackParameter.JAI_VIBRATO_DELAY:
        setting, value = Setting.VIBRATO_DELAY, event.value * SUBFRAME_SECONDS
    elif parameter is TrackParameter.JAI_TREMOLO_DEPTH:
        setting = Setting.TREMOLO_DEPTH
    elif parameter is TrackParameter.JAI_TREMOLO_RATE:
        setting, value = Setting.TREMOLO_RATE, value * JAI_LFO_HERTZ
    elif parameter is TrackParameter.JAI_TREMOLO_DELAY:
        setting, value = Setting.TREMOLO_DELAY, event.value * SUBFRAME_SECONDS

    if setting is not None:
        track = score.tracks.setdefault(event.track, ScoreTrack())
        track.changes.append(Change(event.tick, setting, value))


def _trimmed(score: Score) -> None:
    """Remove empty tracks and events after the loop. Keep note tails crossing the loop end."""
    loop_end = score.end if score.loop is not None else None
    if loop_end is not None:
        score.tempos = [each for each in score.tempos if each[0] < loop_end]

    tracks = {}
    for number, track in score.tracks.items():
        notes = [_until(note, loop_end) for note in track.notes if loop_end is None or note.tick < loop_end]
        if notes:
            notes.sort(key=lambda note: note.tick)
            tracks[number] = ScoreTrack(notes, _tidied(track.changes, loop_end))

    score.tracks = tracks


def _until(note: ScoreNote, loop_end: int | None) -> ScoreNote:
    if loop_end is None or not note.ties:
        return note

    ties = tuple(tie for tie in note.ties if tie.tick < loop_end)
    return replace(note, ties=ties)


def _tidied(changes: list[Change], loop_end: int | None) -> list[Change]:
    current = dict(DEFAULTS)
    last: dict[tuple[int, Setting], float] = {}
    for change in changes:
        if loop_end is None or change.tick < loop_end:
            last[change.tick, change.setting] = change.value

    tidied = []
    for (tick, setting), value in sorted(last.items(), key=lambda item: item[0][0]):
        if not _same(current[setting], value):
            current[setting] = value
            tidied.append(Change(tick, setting, value))

    return tidied


def _same(first: float, second: float) -> bool:
    return math.isclose(first, second, rel_tol=1e-9, abs_tol=1e-12)
