"""Convert played game sequences to Standard MIDI Files.

to_midi() runs the sequence interpreter and maps its performance to MIDI tracks.
Loop selection uses the rendered note events to avoid cutting sustained notes where possible.
"""

import copy
import math
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from functools import partial
from itertools import accumulate
from typing import Any, NamedTuple

from pysar_core.convert.midi.constants import (
    BEND_CENTER,
    BEND_STEP,
    CC_BANK_SELECT,
    CC_BRIGHTNESS,
    CC_DATA_ENTRY,
    CC_DATA_ENTRY_FINE,
    CC_EXPRESSION,
    CC_MODULATION,
    CC_PAN,
    CC_VOLUME,
    CHANNEL_ORDER,
    DATA_BITS,
    JAI_BEND_RANGE,
    LOOP_END,
    LOOP_START,
    MASTER_VOLUME,
    MASTER_VOLUME_MAX,
    MAX_BEND,
    MAX_DATA,
    MAX_TEMPO_VALUE,
    MICROSECONDS_PER_MINUTE,
    MIDI_CHANNELS,
    NOTE_OFF_VELOCITY,
    PAN_STEPS,
    PROGRAMS_PER_BANK,
    RPN_BEND_RANGE,
    RPN_CONTROLLERS,
    RPN_NONE,
    SEMITONES_PER_OCTAVE,
    TEMPO_SIZE,
)
from pysar_core.formats import smf
from pysar_core.formats.smf import Event, MidiFile
from pysar_core.sequence.commands import PAN_CENTER, Command
from pysar_core.sequence.events import (
    JAI_ONE,
    JAI_PARAMETERS,
    NoteOff,
    NoteOn,
    PlayerChange,
    PlayerParameter,
    TrackChange,
    TrackParameter,
)
from pysar_core.sequence.events import Event as PlayedEvent
from pysar_core.sequence.jaiseq.language import JaiSeqLanguage
from pysar_core.sequence.languages import PlayedCode, language_for
from pysar_core.sequence.loops import Loop
from pysar_core.sequence.periods import heard_loop_of, player_ahead
from pysar_core.sequence.playing import DEFAULT_MAX_TICKS, DEFAULT_TEMPO, DEFAULT_TIMEBASE, perform
from pysar_core.sequence.randomness import RandomSource
from pysar_core.sequence.voices import NoInstruments


def to_midi(
    sequence: PlayedCode,
    start: str | Command,
    *,
    tracks: int | None = None,
    variables: Mapping[int, int] | None = None,
    random: RandomSource | None = None,
    choices: Mapping[int, int] | None = None,
    name: str | None = None,
    max_ticks: int = DEFAULT_MAX_TICKS,
    player_settings: Mapping[str, Any] | None = None,
) -> bytes:
    """Render a sequence performance as a Standard MIDI File.

    Loops are written once between loopStart and loopEnd markers. Unsupported game controls are omitted.
    Notes still held at the end are released there. Release tails depend on the MIDI instrument.
    Programs above 127 use successive MIDI banks. JaiSeq adds those program pages to its separate bank ID.
    Distinct JaiSeq bank/program pairs can therefore share a MIDI instrument number.

    Args:
        name: Name of the conductor track. None leaves it unnamed.
        player_settings: Extra settings for the sequence language's player.
        max_ticks: Upper bound on simulated sequence ticks.
    """
    language = language_for(sequence)
    new_player = partial(
        language.player, sequence, start, tracks=tracks, variables=variables, choices=choices, **(player_settings or {})
    )
    ahead = copy.deepcopy(random)
    player = new_player(random=random)
    performance = perform(player, max_ticks=max_ticks)
    playing = {event.track for event in performance.events if isinstance(event, NoteOn)}
    exporter = _Exporter(
        _starting_timebase(performance.events), playing, separate_banks=isinstance(language, JaiSeqLanguage)
    )
    end = player.tick

    again = partial(player_ahead, new_player, ahead)
    loop = heard_loop_of(performance, player.silences, again, NoInstruments())
    loop = performance.loop if loop is None else loop
    if loop is not None:
        loop_start, end = _loop_bounds(performance.events, loop)
        exporter.marker(loop_start, LOOP_START)
        exporter.marker(end, LOOP_END)

    # Events at the loop end belong to the next iteration.
    for event in performance.events:
        if loop is None or event.tick < end:
            exporter.add(event)

    return smf.write_midi(exporter.finish(end, name))


def _loop_bounds(events: list[PlayedEvent], loop: Loop) -> tuple[int, int]:
    """Choose loop boundaries with the fewest notes crossing the start.

    The player detects loops at jumps. Repeating events can begin before that detection point.
    """
    starting, ending, notes = _by_tick(events)
    earliest, length = loop.start_tick, loop.ticks
    while earliest > 0:
        inside, before = earliest, earliest - 1
        repeats = (
            starting[before] == starting[before + length]
            and starting[inside] == starting[inside + length]
            and ending[inside] == ending[inside + length]
        )
        if not repeats:
            break

        earliest = before

    best = _quietest_tick(notes.values(), earliest, loop.start_tick)
    return best, best + length


_PlayedNote = tuple[int, int, int, int | None]


class _Ticks(NamedTuple):
    """Comparable events and note lifetimes indexed by performance tick."""

    starting: dict[int, list[PlayedEvent]]

    ending: dict[int, list[tuple[object, ...]]]

    notes: dict[int, _PlayedNote]


def _by_tick(events: list[PlayedEvent]) -> _Ticks:
    starting: dict[int, list[PlayedEvent]] = defaultdict(list)
    ending: dict[int, list[tuple[object, ...]]] = defaultdict(list)
    notes: dict[int, _PlayedNote] = {}
    for event in events:
        match event:
            case NoteOn():
                if event.voice not in notes:
                    notes[event.voice] = (event.track, event.key, event.tick, None)

                starting[event.tick].append(replace(event, tick=0, time=0.0, voice=0))
            case NoteOff() if event.voice in notes:
                track, key, start, _ = notes[event.voice]
                notes[event.voice] = (track, key, start, event.tick)
                ending[event.tick].append((track, key, event.immediate))
            case TrackChange() | PlayerChange():
                starting[event.tick].append(replace(event, tick=0, time=0.0))

    return _Ticks(starting, ending, notes)


def _quietest_tick(notes: Iterable[_PlayedNote], earliest: int, latest: int) -> int:
    """Find the earliest tick with the fewest notes crossing it.

    Notes cross ticks strictly after their start and before their release.
    """
    changes = [0] * (latest - earliest + 2)
    for _, _, start, end in notes:
        first = max(start + 1, earliest)
        last = latest if end is None else min(end - 1, latest)
        if first <= last:
            changes[first - earliest] += 1
            changes[last - earliest + 1] -= 1

    crossing = list(accumulate(changes[:-1]))
    return earliest + crossing.index(min(crossing))


def _starting_timebase(events: list[PlayedEvent]) -> int:
    timebases = [
        event.value
        for event in events
        if isinstance(event, PlayerChange) and event.tick == 0 and event.parameter is PlayerParameter.TIMEBASE
    ]
    return max(timebases[-1], 1) if timebases else DEFAULT_TIMEBASE


@dataclass(slots=True)
class _TrackState:
    """MIDI controller state for one sequence track."""

    channel: int
    events: list[Event] = field(default_factory=list)

    instrument: tuple[int, int] | None = None

    # Track pan and note pan contribute to the same MIDI controller.
    pan: int = 0
    initial_pan: int = 0

    # MIDI modulation is the product of the game's depth and range.
    mod_depth: int = 0
    mod_range: int = 1

    jai_bends: bool = False


class _Exporter:
    """Accumulate MIDI events from a sequence performance."""

    def __init__(self, division: int, playing: set[int], *, separate_banks: bool) -> None:
        self.division = division
        self.separate_banks = separate_banks

        self.playing = playing

        self.markers: list[Event] = []
        self.tempos: dict[int, Event] = {}
        self.volumes: dict[int, Event] = {}
        self.tracks: dict[int, _TrackState] = {}
        self.tempo = DEFAULT_TEMPO
        self.timebase = division

        self.notes: dict[int, tuple[int, int]] = {}
        self.holders: dict[tuple[int, int], int] = {}

    def add(self, event: PlayedEvent) -> None:
        match event:
            case NoteOn():
                self._note_on(event)
            case NoteOff():
                self._note_off(event.tick, event.voice)
            case TrackChange() if event.parameter in JAI_PARAMETERS:
                if event.track in self.playing:
                    self._jai_change(event)
            case TrackChange():
                self._track_change(event)
            case PlayerChange():
                self._player_change(event)

    def marker(self, tick: int, text: str) -> None:
        self.markers.append(smf.meta_event(tick, smf.META_MARKER, text.encode()))

    def finish(self, end: int, name: str | None) -> MidiFile:
        """Release held notes at end and build the conductor and note tracks."""
        for voice in list(self.notes):
            self._note_off(end, voice)

        conductor = []
        if name is not None:
            encoded = name.encode("latin-1", "replace")
            conductor.append(smf.meta_event(0, smf.META_TRACK_NAME, encoded))

        conductor += [*self.tempos.values(), *self.volumes.values(), *self.markers]
        conductor.append(smf.end_of_track(end))
        midi = MidiFile(self.division, [conductor])
        for number in sorted(self.tracks):
            track = self.tracks[number]
            title = smf.meta_event(0, smf.META_TRACK_NAME, f"Track {number}".encode())
            events = [event for event in track.events if event.tick <= end]
            midi.tracks.append([title, *events, smf.end_of_track(end)])

        return midi

    def _note_on(self, note: NoteOn) -> None:
        track = self._track(note.track)
        if note.continues:
            held = self.notes.get(note.voice)
            if held is None or held[1] == note.key:
                return

            self._note_off(note.tick, note.voice)

        if note.velocity == 0:
            return

        bank, program = divmod(note.program, PROGRAMS_PER_BANK)
        if self.separate_banks:
            bank += note.bank
        instrument = (bank, program)
        if track.instrument != instrument:
            track.instrument = instrument
            bank, program = instrument
            self._control(track, note.tick, CC_BANK_SELECT, bank)
            self._send(track, note.tick, smf.PROGRAM_CHANGE, program)

        if note.initial_pan != track.initial_pan:
            track.initial_pan = note.initial_pan
            self._pan(track, note.tick)

        # A new note on the same key replaces the MIDI voice already playing it.
        holder = self.holders.get((track.channel, note.key))
        if holder is not None:
            self._note_off(note.tick, holder)

        velocity = min(note.velocity, MAX_DATA)
        self._send(track, note.tick, smf.NOTE_ON, note.key, velocity)
        self.notes[note.voice] = (note.track, note.key)
        self.holders[track.channel, note.key] = note.voice

    def _note_off(self, tick: int, voice: int) -> None:
        held = self.notes.pop(voice, None)
        if held is None:
            return

        track = self.tracks[held[0]]
        key = held[1]
        del self.holders[track.channel, key]
        self._send(track, tick, smf.NOTE_OFF, key, NOTE_OFF_VELOCITY)

    def _track_change(self, change: TrackChange) -> None:
        track = self._track(change.track)
        tick, value = change.tick, change.value
        parameter = change.parameter
        if parameter is TrackParameter.VOLUME:
            self._control(track, tick, CC_VOLUME, value)
        elif parameter is TrackParameter.VOLUME2:
            self._control(track, tick, CC_EXPRESSION, value)
        elif parameter is TrackParameter.PAN:
            track.pan = value
            self._pan(track, tick)
        elif parameter is TrackParameter.PITCH_BEND:
            bend = BEND_CENTER + value * BEND_STEP
            low, high = bend & MAX_DATA, bend >> DATA_BITS
            self._send(track, tick, smf.PITCH_BEND, low, high)
        elif parameter is TrackParameter.BEND_RANGE:
            self._bend_range(track, tick, value)
        elif parameter in (TrackParameter.MOD_DEPTH, TrackParameter.MOD_RANGE):
            if change.lfo != 0:
                return

            if parameter is TrackParameter.MOD_DEPTH:
                track.mod_depth = value
            else:
                track.mod_range = value

            self._control(track, tick, CC_MODULATION, track.mod_depth * track.mod_range)
        elif parameter is TrackParameter.LPF_CUTOFF:
            self._control(track, tick, CC_BRIGHTNESS, value)

    def _bend_range(self, track: _TrackState, tick: int, semitones: int) -> None:

        controls = [
            *zip(RPN_CONTROLLERS, RPN_BEND_RANGE, strict=True),
            (CC_DATA_ENTRY, semitones),
            (CC_DATA_ENTRY_FINE, 0),
            *zip(RPN_CONTROLLERS, RPN_NONE, strict=True),
        ]
        for controller, data in controls:
            self._control(track, tick, controller, data)

    def _jai_change(self, change: TrackChange) -> None:
        """Map JaiSeq amplitude and octave offsets to MIDI controls.

        General MIDI squares volume values. JaiSeq reports linear amplitude.
        """
        track = self._track(change.track)
        tick, value = change.tick, change.value / JAI_ONE
        parameter = change.parameter
        if parameter is TrackParameter.JAI_VOLUME:
            level = round(math.sqrt(max(value, 0.0)) * MAX_DATA)
            self._control(track, tick, CC_VOLUME, level)
        elif parameter is TrackParameter.JAI_PAN:
            track.pan = round(value * PAN_STEPS) - PAN_CENTER
            self._pan(track, tick)
        elif parameter is TrackParameter.JAI_PITCH:
            if not track.jai_bends:
                track.jai_bends = True
                self._bend_range(track, tick, JAI_BEND_RANGE)

            semitones = value * SEMITONES_PER_OCTAVE
            bend = BEND_CENTER + round(semitones * BEND_CENTER / JAI_BEND_RANGE)
            bend = min(max(bend, 0), MAX_BEND)
            low, high = bend & MAX_DATA, bend >> DATA_BITS
            self._send(track, tick, smf.PITCH_BEND, low, high)

    def _player_change(self, change: PlayerChange) -> None:
        if change.parameter is PlayerParameter.MAIN_VOLUME:
            volume = min(max(change.value, 0), MAX_DATA)
            level = round(volume * MASTER_VOLUME_MAX / MAX_DATA)
            level_bytes = bytes([level & MAX_DATA, level >> DATA_BITS])
            message = smf.system_exclusive(change.tick, MASTER_VOLUME + level_bytes)
            self._set(self.volumes, message)
            return

        if change.parameter is PlayerParameter.TEMPO:
            self.tempo = change.value
        elif change.parameter is PlayerParameter.TIMEBASE:
            self.timebase = change.value

        if self.tempo and self.timebase:
            ticks_per_minute = self.tempo * self.timebase
            time = MICROSECONDS_PER_MINUTE * self.division / ticks_per_minute
            microseconds = min(max(round(time), 1), MAX_TEMPO_VALUE)
            data = microseconds.to_bytes(TEMPO_SIZE, "big")
            self._set(self.tempos, smf.meta_event(change.tick, smf.META_TEMPO, data))

    def _set(self, settings: dict[int, Event], setting: Event) -> None:
        settings.pop(setting.tick, None)
        latest = next(reversed(settings.values()), None)
        if latest is None or latest.data != setting.data:
            settings[setting.tick] = setting

    def _pan(self, track: _TrackState, tick: int) -> None:
        pan = PAN_CENTER + track.pan + track.initial_pan
        self._control(track, tick, CC_PAN, pan)

    def _control(self, track: _TrackState, tick: int, number: int, value: int) -> None:
        value = min(max(value, 0), MAX_DATA)
        self._send(track, tick, smf.CONTROL_CHANGE, number, value)

    def _send(self, track: _TrackState, tick: int, kind: int, *data: int) -> None:
        track.events.append(smf.channel_message(tick, kind, track.channel, *data))

    def _track(self, number: int) -> _TrackState:
        track = self.tracks.get(number)
        if track is None:
            # JaiSeq can exceed MIDI's channel count. Extra tracks share channels.
            channel = CHANNEL_ORDER[len(self.tracks) % MIDI_CHANNELS]
            track = _TrackState(channel)
            self.tracks[number] = track

        return track
