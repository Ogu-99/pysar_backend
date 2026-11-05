import copy
from collections.abc import Generator, Mapping
from dataclasses import dataclass
from enum import Enum
from functools import partial
from itertools import islice, takewhile
from typing import Any

from pysar_core.rendering import _engine
from pysar_core.rendering.engine import (
    DEFAULT_PAN_CURVE,
    DEFAULT_PAN_MODE,
    NO_SWEEP,
    TRACK_PARAMETERS,
    LoopPass,
    Loops,
    Renderer,
    add_wave,
    file_values,
    loops_now,
)
from pysar_core.rendering.held_notes import Holding
from pysar_core.rendering.instruments import (
    Banks,
    Instruments,
    note_envelope,
    note_pitch,
    played_key,
)
from pysar_core.rendering.systems import WII, SoundSystem
from pysar_core.rendering.table_voices import TableNotes, settle_of
from pysar_core.sequence.commands import FULL_VOLUME, PAN_CENTER, PAN_RANGE, Command
from pysar_core.sequence.events import (
    Event,
    NoteOff,
    NoteOn,
    OscillatorChange,
    PlayerChange,
    PlayerParameter,
    Sweep,
    TrackChange,
    TrackEnd,
)
from pysar_core.sequence.heard_ahead import Ahead
from pysar_core.sequence.languages import PlayedCode, language_for
from pysar_core.sequence.loops import Loop
from pysar_core.sequence.periods import player_ahead
from pysar_core.sequence.playing import SequencePlayer
from pysar_core.sequence.randomness import RandomSource
from pysar_core.sequence.tracks import DEFAULT_PRIORITY, MAX_VELOCITY
from pysar_core.sounds import Instrument


KEEP = -1
KEEP_ENVELOPE = (KEEP,) * 5
FULL_ENVELOPE = (127, 0, 127, 127, 127)
SILENT = 0.0
_FRAME_TOLERANCE = 1e-9
STEP_SECONDS = 10.0


@dataclass(frozen=True, slots=True)
class KeyChange:
    frame: int
    track: int
    key: int
    down: bool


@dataclass(frozen=True, slots=True)
class _PassStart:
    tick: int
    frame: int
    events: int
    notes: int
    sounding: bool
    state: object = None


class _PassEnd(Enum):
    ANOTHER = "another"
    HELD_NOTES = "held notes"


class SequenceRenderer(Renderer):
    def __init__(
        self,
        sequence: PlayedCode,
        start: str | Command,
        instruments: Instruments | list[Instruments | None] | Banks,
        *,
        volume: float = 1.0,
        pan_mode: int = DEFAULT_PAN_MODE,
        pan_curve: int = DEFAULT_PAN_CURVE,
        tracks: int | None = None,
        heard_tracks: int | None = None,
        variables: Mapping[int, int] | None = None,
        channel_priority: int = DEFAULT_PRIORITY,
        release_priority_fix: bool = False,
        random: RandomSource | None = None,
        choices: Mapping[int, int] | None = None,
        system: SoundSystem = WII,
        player_settings: Mapping[str, Any] | None = None,
        look_ahead: bool = True,
        known: Ahead | None = None,
    ) -> None:
        super().__init__(volume, pan_mode, pan_curve, system)
        if isinstance(instruments, Instruments):
            instruments = [instruments]

        banks = instruments if isinstance(instruments, Banks) else Banks(instruments)
        self.banks = banks
        language = language_for(sequence)
        settings: dict[str, Any] = {
            "tracks": tracks,
            "variables": variables,
            "channel_priority": channel_priority,
            "random": random,
            "choices": choices,
            "voice_limit": system.voices,
            "release_priority_fix": release_priority_fix,
            **(player_settings or {}),
        }
        ahead = partial(language.player, sequence, start, voices=banks, **settings)
        ahead = partial(player_ahead, ahead, copy.deepcopy(random))
        self._holding = Holding(
            ahead, system.frame_seconds, looks_ahead=look_ahead, known=known
        )
        self.player: SequencePlayer = language.player(
            sequence, start, voices=banks, ends_reported=True, **settings
        )
        self.heard_tracks = heard_tracks
        self._waves: dict[tuple[int, int], tuple[int, ...]] = {}
        self._instrument_volumes: dict[int, float] = {}
        self._looping_notes: dict[int, tuple[Instrument, int]] = {}
        self.key_changes: list[KeyChange] | None = None
        self._keys: dict[int, tuple[int, int]] = {}
        self.events: list[Event] | None = None
        self._events_played = 0
        self._notes_played = 0
        self._idle = False
        self._table_notes = TableNotes()
        self._engine_tracks: dict[int, int] = {}

    @property
    def finished(self) -> bool:
        return self._over and not self._sounding

    @property
    def holding(self) -> bool:
        return self._idle

    @property
    def _over(self) -> bool:
        return self.player.ended or self.stopped or self._idle

    def follow_keys(self) -> None:
        self.key_changes = []

    def record_events(self) -> None:
        self.events = []

    def load(self) -> None:
        self.banks.load()

    def step(
        self,
        *,
        idle_ticks: bool = False,
        until_tick: int | None = None,
        until_frame: int | None = None,
    ) -> bytes:
        next_tick = self._next_tick_frame()
        if next_tick is None:
            return b""

        limit = self.frame + self.system.frames_in(STEP_SECONDS)
        if until_frame is not None:
            limit = min(limit, until_frame)

        if limit <= self.frame:
            return b""

        if next_tick >= limit:
            return self._render_until(limit)

        before = self._render_until(next_tick)
        loop = self.player.loop
        self._play_tick()
        until_tick = self._holding.adopt_loop(self.player, until_tick)
        hold_tick, hold_frame = self._hold_bounds() if idle_ticks else (None, None)
        if hold_frame is not None and hold_frame <= self.frame:
            return before

        if hold_tick is not None:
            until_tick = hold_tick if until_tick is None else min(until_tick, hold_tick)

        if idle_ticks and self.player.loop is loop:
            last = limit if until_frame is None else min(until_frame, limit)
            if hold_frame is not None:
                last = min(last, hold_frame)

            self._skip_idle_ticks(until_tick, last)

        following = self._next_tick_frame()
        if following is None or (idle_ticks and self._goes_quiet()):
            return before

        return b"".join((before, self._render_until(min(following, limit))))

    def play(self, loops: Loops, last_frame: int | None) -> Generator[bytes, None, LoopPass | None]:
        player = self.player
        # A loop that takes minutes can go round as what's heard of it does
        self._holding.look_ahead(self.banks)
        # The time through the loop that the next tick plays in, once known
        pass_start = None
        # The times through the loop played after those that loops asks for
        extra = 0
        while not player.ended and not self.stopped:
            self._holding.begin()

            forced = last_frame is not None and self.frame >= last_frame
            held = self._holds_now(forced=forced)
            if held is None and self._goes_quiet():
                held = self._holds_now(forced=True)
                held = self.frame if held is None else held

            if held is not None:
                self._idle = True
                self._held_from = held
                return None

            # The next tick this looks at, which step() doesn't play along
            heard = self._holding.heard_bound(player)
            until_tick = self._holding.adopt_loop(player)
            if heard is not None:
                until_tick = heard if until_tick is None else min(until_tick, heard)

            loop = player.loop
            wanted = loops_now(loops)
            if loop is not None and wanted is None:
                until_tick = _next_pass_end(loop, player.tick)
            elif loop is not None and wanted is not None:
                end_tick = loop.end_tick + (wanted + extra) * loop.ticks
                start_tick = end_tick - loop.ticks
                if player.tick >= end_tick:
                    # A loop that only holds notes goes on while others that
                    # sounded before fade out, see _holds_now()
                    if self._holding.holding_loop(player, self._looping):
                        extra += 1
                        continue

                    ended = None
                    if wanted > 0 and pass_start is not None:
                        ended = self._pass_end(loop, pass_start, start_tick)

                    if ended is _PassEnd.ANOTHER:
                        extra += 1
                        continue

                    if ended is _PassEnd.HELD_NOTES:
                        self._idle = True
                        return None

                    self.stop()
                    return ended

                ahead = wanted > 0 and player.tick < start_tick
                until_tick = start_tick if ahead else end_tick

            if last_frame is not None and self.frame >= last_frame:
                self.stop()
                return None

            if loop is not None and _starts_a_pass(loop, player.tick):
                pass_start = self._pass_start()

            piece = self.step(
                idle_ticks=True, until_tick=until_tick, until_frame=last_frame
            )
            self._holding.spend()
            yield piece

        return None

    def _holds_now(self, *, forced: bool) -> int | None:
        state = self.player, self._sounding, self._looping, self._now, self.frame
        due = partial(self.held_loop_end, 0)
        return self._holding.holds_now(*state, due, forced=forced)

    def _goes_quiet(self) -> bool:
        now = bool(self._sounding), self.frame, self._next_tick_frame()
        return self._holding.goes_quiet(self.player, *now, self._frame_of)

    def _hold_bounds(self) -> tuple[int | None, int | None]:
        return self._holding.bounds(
            self.player,
            self._sounding,
            self._looping,
            self._now,
            self.frame,
            self._frame_of,
        )

    @property
    def _now(self) -> float:
        return self.frame * self.system.frame_seconds

    def _pass_start(self) -> _PassStart:
        events, notes = self._events_played, self._notes_played
        sounding = bool(self._sounding)
        loop = self.player.loop
        state = None if loop is None or loop.exact else self.player.state()
        tick = self.player.tick
        return _PassStart(tick, self.frame, events, notes, sounding, state)

    def _pass_end(self, loop: Loop, start: _PassStart, start_tick: int) -> LoopPass | _PassEnd | None:
        if start.tick != start_tick or self.player.tick != start_tick + loop.ticks:
            return None

        frames = start.frame, self.frame
        exact = self._repeats(loop, start)
        if self._events_played != start.events:
            alone = self._notes_played == start.notes and start.sounding
            return LoopPass(*frames, exact and not alone)

        if not start.sounding:
            return LoopPass(*frames, exact)

        if not self._sounding or not self._sounding <= self._looping.keys():
            return _PassEnd.ANOTHER

        return _PassEnd.HELD_NOTES if loop.exact else LoopPass(*frames, False)

    def _repeats(self, loop: Loop, start: _PassStart) -> bool:
        if loop.exact:
            return True

        return start.state is not None and start.state == self.player.state()

    def render(self, frames: int) -> bytes:
        end = self.frame + frames
        chunks = []
        while self.frame < end and not self.finished:
            next_tick = self._next_tick_frame()
            if next_tick is not None and next_tick <= self.frame:
                self._play_tick()
            else:
                until = end if next_tick is None else min(end, next_tick)
                chunks.append(self._render_until(until))

        return b"".join(chunks)

    #
    # Ticks
    #

    def _next_tick_frame(self) -> int | None:
        if self.player.ended or self.stopped:
            return None

        return self._frame_of(self.player.time)

    def _frame_of(self, time: float) -> int:
        # JAudio2 updates voices before its sequence, so ticks affect the
        # following audio frame.
        frame = int(time / self.system.frame_seconds + _FRAME_TOLERANCE)
        return frame + 1 if self.system.updates_voices_first else frame

    def _skip_idle_ticks(self, until_tick: int | None, until_frame: int | None) -> None:
        player = self.player
        # The engine moves sweeps on at every tick
        if self.stopped or _engine.ticks_sweep(self._engine):
            return

        most = None if until_tick is None else until_tick - player.tick
        ticks = player.idle_ticks(most)
        if until_frame is not None:
            # The ticks come later and later, so the count ends at the first
            # one that's too late
            frames = map(self._frame_of, islice(player.next_tick_times(), ticks))
            ticks = sum(1 for _ in takewhile(lambda frame: frame < until_frame, frames))

        player.skip(ticks)

    def _play_tick(self) -> None:
        # The sweeps that count ticks move on before the tick's notes start
        _engine.tick(self._engine)
        with file_values():
            events = self.player.step()
            if self.events is not None:
                self.events += events

            self._holding.add(events)
            self._events_played += len(events)
            for event in events:
                if isinstance(event, NoteOn) and not event.continues:
                    self._notes_played += 1

                self._apply(event)

        # The notes it holds at its end sound on by themselves from here
        if self.player.ended:
            self._held_from = self.frame

    def _apply(self, event: Event) -> None:
        match event:
            case NoteOn():
                self._note_on(event)
            case NoteOff():
                self._note_off(event)
            case TrackChange() if event.parameter in TRACK_PARAMETERS:
                parameter = TRACK_PARAMETERS[event.parameter]
                track, value, lfo = event.track, event.value, event.lfo
                engine_track = self._engine_track(track)
                _engine.set_track(self._engine, engine_track, parameter, value, lfo)
            case PlayerChange(parameter=PlayerParameter.MAIN_VOLUME):
                _engine.set_main_volume(self._engine, event.value)
            case OscillatorChange() if self.system.jaudio1_voices:
                track = self._engine_track(event.track)
                self._table_notes.set_track_oscillator(self._engine, track, event)
            case TrackEnd() if self.system.jaudio1_voices:
                _engine.end_track(self._engine, self._engine_track(event.track))

    def _render_until(self, frame: int) -> bytes:
        # Without ticks to come, the audio ends with the last note
        return self._render(frame - self.frame, until_silent=self._over)

    #
    # Notes
    #

    def _note_on(self, note: NoteOn) -> None:
        # The library squares the velocity, as the engine squares the volume
        # of a track
        velocity = (note.velocity / MAX_VELOCITY) ** 2
        if not self._heard(note.track):
            velocity = SILENT

        sweep = _sweep(note.sweep)
        envelope = (note.attack, note.hold, note.decay, note.sustain, note.release)

        if note.continues:
            self._continue_note(note, velocity, envelope, sweep)
            return

        # The player only starts notes the instruments play
        bank = self.banks.bank(note.bank)
        played = (note.program, played_key(note), note.velocity)
        instrument = None if bank is None else bank.find(*played)
        if bank is None or instrument is None:
            raise RuntimeError(f"No instrument plays the note of voice {note.voice}.")

        tables = self.system.jaudio_voices and instrument.oscillators is not None
        if tables:
            parts = FULL_ENVELOPE
            instrument_volume, tune, pan = self._table_notes.parameters(
                instrument, played_key(note), note.velocity
            )
        else:
            parts = note_envelope(note, instrument)
            instrument_volume = instrument.volume / FULL_VOLUME
            tune = instrument.tune
            pan = (instrument.pan - PAN_CENTER + note.initial_pan) / PAN_RANGE

        started = _engine.note_on(
            self._engine,
            note.voice,
            self._engine_track(note.track),
            self._wave_channels(note.bank, bank, instrument.wave),
            note.key,
            instrument.original_key,
            tune,
            velocity * instrument_volume,
            pan,
            parts,
            sweep,
            instrument.interpolation,
        )
        if not started:
            self.player.end_voice(note.voice, note.time)
            return

        settled = None
        if tables:
            own = self.system.jaudio1_voices
            self._table_notes.start(self._engine, note.voice, instrument, note, own=own)
            settled = settle_of(instrument, note)

        self._press(note.voice, note.track, note.key)
        self._sounding.add(note.voice)
        self._instrument_volumes[note.voice] = instrument_volume
        pitch = note_pitch(instrument, note.key)
        wave = bank.wave(instrument.wave)
        self._remember_loop(note.voice, wave, pitch, parts, settled=settled)
        if note.voice in self._looping:
            self._looping_notes[note.voice] = instrument, note.key

    def _continue_note(
        self,
        note: NoteOn,
        velocity: float,
        envelope: tuple[int | None, ...],
        sweep: tuple[float, int, bool],
    ) -> None:
        # The Wii drops the instrument's volume on a tie.
        parts = tuple(KEEP if part is None else part for part in envelope)
        # JAudio2's notes keep their oscillators
        if self.system.jaudio_voices:
            parts = KEEP_ENVELOPE

        voice, key = note.voice, note.key
        if self._keys.get(voice, (note.track, key)) != (note.track, key):
            self._let_go(voice)
            self._press(voice, note.track, key)

        volume = velocity
        if self.system.ties_keep_instrument_volume:
            volume *= self._instrument_volumes.get(voice, 1.0)

        _engine.continue_note(self._engine, voice, key, volume, parts, sweep)
        # A looping note goes through its loop at the pitch of its new key
        looping = self._looping_notes.get(voice)
        if looping is not None and looping[1] != key:
            instrument = looping[0]
            self._looping_notes[voice] = instrument, key
            self._retune_loop(voice, note_pitch(instrument, key))

    def _note_off(self, note: NoteOff) -> None:
        self._let_go(note.voice)
        # A released note no longer counts for the loops a rendering waits for
        self._looping.pop(note.voice, None)
        self._looping_notes.pop(note.voice, None)
        if not note.immediate:
            # The 3DS gives notes that a key group cuts off a release of their
            # own, the others keep theirs
            release = KEEP if note.release is None else note.release
            _engine.release(self._engine, note.voice, release)
            return

        # An immediate note off stops the note without its release
        _engine.stop(self._engine, note.voice)
        self._sounding.discard(note.voice)
        self._ended(note.voice)

    def _press(self, voice: int, track: int, key: int) -> None:
        if self.key_changes is not None and self._heard(track):
            self._keys[voice] = track, key
            self.key_changes.append(KeyChange(self.frame, track, key, down=True))

    def _let_go(self, voice: int) -> None:
        pressed = self._keys.pop(voice, None)
        if pressed is not None and self.key_changes is not None:
            track, key = pressed
            self.key_changes.append(KeyChange(self.frame, track, key, down=False))

    def _heard(self, track: int) -> bool:
        heard = self.heard_tracks
        return heard is None or bool(heard >> track & 1)

    def _ended(self, voice: int) -> None:
        self._let_go(voice)
        self._instrument_volumes.pop(voice, None)
        self._looping_notes.pop(voice, None)
        # The note stopped in the frames just rendered, by their end
        self.player.end_voice(voice, self.frame * self.system.frame_seconds)

    def _engine_track(self, track: int) -> int:
        # JaiSeq numbers tracks by tree position. Assign engine slots as they
        # first play, sharing the last slot if the tree exhausts them.
        if not self.system.jaudio_voices:
            return track

        number = self._engine_tracks.get(track)
        if number is None:
            number = min(len(self._engine_tracks), self.system.tracks - 1)
            self._engine_tracks[track] = number

        return number

    def _wave_channels(
        self, bank_number: int, bank: Instruments, index: int
    ) -> tuple[int, ...]:
        channels = self._waves.get((bank_number, index))
        if channels is None:
            channels = add_wave(self._engine, bank.wave(index))
            self._waves[bank_number, index] = channels

        return channels


def _starts_a_pass(loop: Loop, tick: int) -> bool:
    if loop.ticks <= 0 or tick < loop.end_tick:
        return False

    return (tick - loop.end_tick) % loop.ticks == 0


def _next_pass_end(loop: Loop, tick: int) -> int:
    if tick < loop.end_tick or loop.ticks <= 0:
        return max(tick, loop.end_tick)

    passes = (tick - loop.end_tick) // loop.ticks + 1
    return loop.end_tick + passes * loop.ticks


def _sweep(sweep: Sweep | None) -> tuple[float, int, bool]:
    # JAudio sweeps count subframes, which the engine advances per frame.
    if sweep is None:
        return NO_SWEEP

    return sweep.semitones, sweep.length, sweep.in_milliseconds or sweep.in_subframes
