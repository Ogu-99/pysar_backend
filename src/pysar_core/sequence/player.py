"""Play Nintendo SDK sequences as timestamped events.

Player runs a SEQ command graph in its dialect and manages track scheduling. A VoiceModel supplies instrument lifetimes
without producing PCM. The shared playing.perform() collector returns events and loop information for the run.
"""

from collections.abc import Iterable, Mapping, Set
from dataclasses import replace
from itertools import islice

from pysar_core.sequence.bytecode import Sequence
from pysar_core.sequence.clocks import clock_of
from pysar_core.sequence.commands import FULL_VOLUME, TRACKS, Command, MuteMode
from pysar_core.sequence.events import (
    EndReason,
    NoteOn,
    PlayerChange,
    PlayerParameter,
    Sweep,
    TrackChange,
    TrackEnd,
    TrackParameter,
    TrackStart,
)
from pysar_core.sequence.interpreter import Interpreter
from pysar_core.sequence.playing import MAX_COMMANDS_PER_TICK, Hang, LoopState, PlayerCore
from pysar_core.sequence.randomness import Draw, Drawing, GameRandom, RandomSource
from pysar_core.sequence.starts import initial_variables, start_of
from pysar_core.sequence.tracks import (
    DEFAULT_LFO,
    DEFAULT_PRIORITY,
    MAX_ENVELOPE,
    MAX_VELOCITY,
    RAMP_PARAMETERS,
    Ramp,
    Track,
    count_down,
    forget,
    held,
    idle_ticks,
    stuck,
)
from pysar_core.sequence.voices import MAX_VOICES, Glide, Voice, VoiceInfo, VoiceModel

DEFAULT_MAIN_VOLUME = FULL_VOLUME

SWEEP_STEPS = 64
BEND_FULL = 128
SEMITONES_PER_OCTAVE = 12
PORTA_TIME_SHIFT = 5
PORTA_STEP_MILLISECONDS = 5
MILLISECONDS_PER_SECOND = 1000


class Player(PlayerCore):
    def __init__(
        self,
        sequence: Sequence,
        start: str | Command,
        *,
        tracks: int | None = None,
        variables: Mapping[int, int] | None = None,
        channel_priority: int = DEFAULT_PRIORITY,
        random: RandomSource | None = None,
        choices: Mapping[int, int] | None = None,
        record_draws: bool = False,
        voices: VoiceModel | None = None,
        voice_limit: int = MAX_VOICES,
        release_priority_fix: bool = False,
        ends_reported: bool = False,
    ) -> None:
        super().__init__(
            clock_of(sequence.dialect),
            voices=voices,
            voice_limit=voice_limit,
            release_priority_fix=release_priority_fix,
            ends_reported=ends_reported,
        )
        self.items = sequence.commands
        self.dialect = sequence.dialect
        self.positions = sequence.positions()
        self._start, tracks = start_of(sequence, start, tracks, self.positions)
        self.channel_priority = channel_priority

        self.main_volume = DEFAULT_MAIN_VOLUME
        self._main_volume_ramp = Ramp(self.main_volume, self.main_volume)

        self._first = self._new_track(0)
        self.tracks: list[Track | None] = [self._first]
        for number in range(1, TRACKS):
            used = tracks >> number & 1
            self.tracks.append(self._new_track(number) if used else None)

        drawing = Drawing(random if random is not None else GameRandom(), choices, record=record_draws)
        self._interpreter = Interpreter(
            self.items,
            self.positions,
            self.dialect,
            self,
            variables=initial_variables(variables or {}),
            drawing=drawing,
        )

    def _new_track(self, number: int) -> Track:
        lfos = [dict(DEFAULT_LFO) for _ in range(self.dialect.lfos)]
        return Track(number, lfos=lfos)

    @property
    def variables(self) -> list[int]:
        return self._interpreter.variables

    @property
    def draws(self) -> list[Draw]:
        return self._interpreter.drawing.draws

    @property
    def program_variables(self) -> list[int]:
        return self._interpreter.program_variables

    @property
    def input_variables(self) -> list[int]:
        """Return the variables the sequence read before setting them, in the order it read them."""
        return self._interpreter.input_variables

    def _begin(self) -> None:
        for parameter, value in (
            (PlayerParameter.TEMPO, self.tempo),
            (PlayerParameter.TIMEBASE, self.timebase),
            (PlayerParameter.MAIN_VOLUME, self.main_volume),
        ):
            self._events.append(PlayerChange(0, 0.0, parameter, value))

        self.open(self._first, self._start)

    def _run_tracks(self) -> None:
        self._interpreter.jumped.clear()
        main_volume = self._main_volume_ramp
        if main_volume.moving:
            main_volume.update()
            self.change(PlayerParameter.MAIN_VOLUME, main_volume.value)

        for number in range(TRACKS):
            track = self.tracks[number]
            if track is None:
                continue

            if track.voices:
                self._count_down_notes(track)

            if self._run_tick(track):
                self.close(track)
                self.tracks[number] = None
                self._events.append(TrackEnd(self.tick, self.time, number))
            elif track.changed or track.ramps_moved:
                self._report_parameters(track)

    def _finished(self) -> bool:
        return not any(track is not None and track.is_open for track in self.tracks)

    def _idle_ticks(self, most: int | None) -> int | None:
        if self._main_volume_ramp.moving:
            return 0

        idle = most
        for track in self.tracks:
            if track is not None and track.is_open:
                ticks = idle_ticks(track)
                if ticks == 0:
                    return 0

                if ticks is not None:
                    idle = ticks if idle is None else min(idle, ticks)

        return idle

    def _count_down(self, ticks: int) -> None:
        for track in self.tracks:
            if track is not None and track.is_open:
                count_down(track, ticks)

    def _forget(self, voice: Voice) -> None:
        track = self.tracks[voice.track]
        if track is not None:
            forget(track, voice)

    def _count_down_notes(self, track: Track) -> None:
        if not track.is_open:
            return

        for voice in track.voices:
            if voice.length > 0:
                voice.length -= 1

            if voice.length == 0 and not voice.released and not held(track, voice):
                self._release(track, voice)

    def _run_tick(self, track: Track) -> bool:
        if not track.is_open:
            return False

        if track.ramping:
            for ramp in track.ramps:
                if ramp.moving:
                    ramp.update()
                    track.ramps_moved = True

        if track.waits_for_notes:
            if track.voices:
                return False

            track.waits_for_notes = False

        if track.wait > 0:
            track.wait -= 1
            if track.wait > 0:
                return False

        limit = self.dialect.commands_per_tick
        commands = 0
        while track.wait == 0 and not track.waits_for_notes:
            commands += 1
            if limit is not None and commands > limit:
                self.warn(track, f"track exceeds {limit} commands in one tick")
                return False

            if commands > MAX_COMMANDS_PER_TICK:
                raise Hang

            if self._interpreter.run_next(track):
                return True

        return False

    def _stall(self) -> EndReason | None:
        waits_for_notes = False
        for track in self.tracks:
            if track is None or not track.is_open:
                continue

            if not stuck(track):
                return None

            waits_for_notes |= track.waits_for_notes

        return EndReason.ENDLESS_NOTES if waits_for_notes else EndReason.STALLED

    @property
    def moving(self) -> bool:
        return self._main_volume_ramp.moving or any(
            ramp.moving for track in self.tracks if track is not None for ramp in track.ramps
        )

    def _jumped(self) -> Set[int]:
        return self._interpreter.jumped

    def _loop_state(self) -> LoopState:
        tracks = [track for track in self.tracks if track is not None]
        share = self.loops.share
        variables = share(tuple(self.variables))
        parts = {track.number: share((track.number, track.flow(self.time))) for track in tracks}
        flow = (variables, tuple(parts.values()))
        content = (self.main_volume, self._main_volume_ramp.state(), tuple(share(track.content()) for track in tracks))

        random_flow = self._interpreter.random_flow
        return LoopState(flow, content, tracks, random_flow, parts, (variables,))

    def move_main_volume(self, value: int, ticks: int) -> None:
        self._main_volume_ramp.move_to(value, ticks)
        if ticks <= 0:
            self.change(PlayerParameter.MAIN_VOLUME, value)

    def _set(self, parameter: PlayerParameter, value: int) -> int:
        if parameter is PlayerParameter.MAIN_VOLUME:
            current, self.main_volume = self.main_volume, value
            return current

        return super()._set(parameter, value)

    def _report_parameters(self, track: Track) -> None:
        if not track.is_open:
            return

        changed = track.changed
        if not changed and not track.ramps_moved:
            return

        track.changed = track.ramps_moved = False
        if changed:
            self._report_settings(track, track.parameters.items(), 0)

        reported = track.reported_ramps
        for index, ramp in enumerate(track.ramps):
            value = ramp.value
            if reported[index] != value:
                reported[index] = value
                self._report_change(track, RAMP_PARAMETERS[index], value, 0)

        if changed:
            for lfo, settings in enumerate(track.lfos):
                self._report_settings(track, settings.items(), lfo)

    def _report_settings(self, track: Track, settings: Iterable[tuple[TrackParameter, int]], lfo: int) -> None:
        for parameter, value in settings:
            key = (parameter, lfo)
            if track.reported.get(key) != value:
                track.reported[key] = value
                self._report_change(track, parameter, value, lfo)

    def _report_change(self, track: Track, parameter: TrackParameter, value: int, lfo: int) -> None:
        event = TrackChange(self.tick, self.time, track.number, parameter, value, lfo)
        self._events.append(event)

    def open(self, track: Track, position: int) -> None:
        track.position = position
        track.stack.clear()
        track.wait = 0
        track.waits_for_notes = False
        track.is_open = True
        command = self.items[position]
        if isinstance(command, Command):
            self._events.append(TrackStart(self.tick, self.time, track.number, command))

    def close(self, track: Track) -> None:
        self.release_all(track)
        track.is_open = False

    def mute(self, track: Track, mode: int) -> None:
        if mode == MuteMode.OFF:
            track.muted = False
        elif mode == MuteMode.NO_STOP:
            track.muted = True
        elif mode == MuteMode.RELEASE:
            self.release_all(track)
            track.muted = True
        elif mode == MuteMode.STOP:
            for voice in track.voices:
                self._release(track, voice, immediately=True)

            track.voices.clear()
            track.muted = True

    def release_all(self, track: Track) -> None:
        for voice in track.voices:
            self._release(track, voice)

        track.voices.clear()

    def _release(self, track: Track, voice: Voice, *, immediately: bool = False, release: int | None = None) -> None:
        self._release_voice(track.number, voice, immediately=immediately, release=release)

    def _steal(self, voice: Voice) -> None:
        owner = self.tracks[voice.track]
        if owner is not None:
            self._release(owner, voice, immediately=True)

    def note_on(self, track: Track, key: int, velocity: int, length: int) -> None:
        velocity = velocity * track.velocity_range // MAX_VELOCITY
        voice = None
        if track.tie and track.voices:
            voice = track.voices[-1]

        if track.monophonic and track.voices:
            voice = track.voices[-1]
            if voice.released:
                self._release(track, voice, immediately=True)
                forget(track, voice)
                voice = None
            else:
                voice.length = length

        note = self._note_event(track, voice, key, velocity, length)
        glide = self._glide(note.sweep)
        if voice is not None:
            self._voices.retune(voice, self.time, key - voice.key, glide)
            voice.key = key
        else:
            info = self._voice_info(track, note, length)
            priority = self.channel_priority + track.priority
            if info is None or not self._make_room(priority):
                return

            length = -1 if track.tie else length
            voice = Voice(note.voice, track.number, key, length, info, priority)
            self._release_alternates(track, info.alternate_assign)
            self._add_voice(voice, glide)
            track.voices.append(voice)

        self._events.append(note)
        track.porta_key = key

    def _glide(self, sweep: Sweep | None) -> Glide | None:
        if sweep is None or sweep.length <= 0:
            return None

        if sweep.in_milliseconds:
            return self.time + sweep.length / MILLISECONDS_PER_SECOND, sweep.semitones, 0.0

        # Tick sweeps hold each step for a tick. A ramp through the middle of each step plays as much of the wave.
        steps = sweep.length
        until = next(islice(self.next_tick_times(), steps, None))
        half_step = sweep.semitones / (2 * steps)
        return until, sweep.semitones + half_step, half_step

    def _voice_info(self, track: Track, note: NoteOn, length: int) -> VoiceInfo | None:
        info = self.voice_model.voice_info(note)
        bent = _bent(info, track)
        if bent is not info and track.random_bend and track.note_wait and length < 0:
            self._interpreter.random_flow += 1

        return bent

    def _note_event(self, track: Track, voice: Voice | None, key: int, velocity: int, length: int) -> NoteOn:
        number = self._new_voice_number() if voice is None else voice.number
        envelope = track.envelope
        return NoteOn(
            self.tick,
            self.time,
            track.number,
            number,
            key,
            velocity,
            None if track.tie or length < 0 else length,
            track.program,
            track.initial_pan,
            self.channel_priority + track.priority,
            _set_by_track(envelope.attack),
            _set_by_track(envelope.decay),
            _set_by_track(envelope.sustain),
            _set_by_track(envelope.release),
            _set_by_track(envelope.hold),
            _sweep(track, key, length),
            continues=voice is not None,
            bank=track.bank,
        )

    def _release_alternates(self, track: Track, group: int) -> None:
        if group == 0:
            return

        release = self.dialect.key_group_release
        for voice in track.voices:
            if voice.info.alternate_assign == group:
                self._release(track, voice, release=release)


def _bent(info: VoiceInfo | None, track: Track) -> VoiceInfo | None:
    # This compensates for a half-semitone upward bend ending the sample about 50 ms early.
    bend = track.pitch_bend.value
    if info is None or info.duration is None or not bend:
        return info

    semitones = bend / BEND_FULL * track.parameters[TrackParameter.BEND_RANGE]
    faster = 2 ** (semitones / SEMITONES_PER_OCTAVE)
    return replace(info, duration=info.duration / faster)


def _set_by_track(part: int) -> int | None:
    return part if part <= MAX_ENVELOPE else None


def _sweep(track: Track, key: int, length: int) -> Sweep | None:
    semitones = track.sweep_pitch / SWEEP_STEPS
    if track.porta:
        semitones += track.porta_key - key

    if semitones == 0:
        return None

    if track.porta_time == 0:
        return Sweep(semitones, length) if length > 0 else None

    steps = int(track.porta_time * track.porta_time * abs(semitones))
    milliseconds = (steps >> PORTA_TIME_SHIFT) * PORTA_STEP_MILLISECONDS
    return Sweep(semitones, milliseconds, in_milliseconds=True)
