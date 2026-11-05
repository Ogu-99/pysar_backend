from collections.abc import Callable, Mapping
from typing import Any, Protocol

from pysar_core.sequence.commands import (
    MAX_KEY,
    PAN_CENTER,
    SIMPLE_ENCODINGS,
    TRACKS,
    AllocTrack,
    Argument,
    Command,
    Data,
    Encoding,
    ExCommand,
    ExOpcode,
    Jump,
    Note,
    Opcode,
    OpenTrack,
    Random,
    Simple,
    Variable,
)
from pysar_core.sequence.dialect import Dialect
from pysar_core.sequence.events import (
    Event,
    PlayerParameter,
    PrintVar,
    TrackParameter,
    UserProc,
)
from pysar_core.sequence.randomness import Drawing
from pysar_core.sequence.tracks import Envelope, Frame, Ramp, Track
from pysar_core.sequence.variables import (
    COMPARISONS,
    LOCAL_AND_GLOBAL_VARIABLES,
    TRACK_VARIABLES,
    calculate,
    cast,
    s8,
    s16,
)

MAX_TEMPO = 1023

MAX_PROGRAM = 0xFFFF

DAMPER_ON = 64

_KEY_MASK = 0xFF
_U16_MASK = 0xFFFF

_OTHER_SPEED = {
    TrackParameter.MOD_SPEED: TrackParameter.MOD_PERIOD,
    TrackParameter.MOD_PERIOD: TrackParameter.MOD_SPEED,
}

_PARAMETER_COMMANDS: dict[int, TrackParameter] = {
    Opcode.BEND_RANGE: TrackParameter.BEND_RANGE,
    Opcode.LPF_CUTOFF: TrackParameter.LPF_CUTOFF,
    Opcode.BIQUAD_TYPE: TrackParameter.BIQUAD_TYPE,
    Opcode.BIQUAD_VALUE: TrackParameter.BIQUAD_VALUE,
    Opcode.MAINSEND: TrackParameter.MAIN_SEND,
    Opcode.FXSEND_A: TrackParameter.FX_SEND_A,
    Opcode.FXSEND_B: TrackParameter.FX_SEND_B,
    Opcode.FXSEND_C: TrackParameter.FX_SEND_C,
}

_LFO_COMMANDS: dict[int, TrackParameter] = {
    Opcode.MOD_DEPTH: TrackParameter.MOD_DEPTH,
    Opcode.MOD_SPEED: TrackParameter.MOD_SPEED,
    Opcode.MOD_RANGE: TrackParameter.MOD_RANGE,
    Opcode.MOD_TYPE: TrackParameter.MOD_TYPE,
    Opcode.MOD_DELAY: TrackParameter.MOD_DELAY,
}
_MORE_LFO_COMMANDS: dict[int, TrackParameter] = {
    Opcode.MOD_PHASE: TrackParameter.MOD_PHASE,
    Opcode.MOD_CURVE: TrackParameter.MOD_CURVE,
    Opcode.MOD_PERIOD: TrackParameter.MOD_PERIOD,
}
_FIRST_LFO_COMMANDS = _LFO_COMMANDS | _MORE_LFO_COMMANDS

_EX_LFO_SETTINGS = (
    TrackParameter.MOD_CURVE,
    TrackParameter.MOD_PHASE,
    TrackParameter.MOD_DEPTH,
    TrackParameter.MOD_SPEED,
    TrackParameter.MOD_TYPE,
    TrackParameter.MOD_RANGE,
)
_EX_LFO_TIMES = (TrackParameter.MOD_DELAY, TrackParameter.MOD_PERIOD)
_MORE_LFOS = range(1, 4)

_EX_LFO_COMMANDS: dict[int, tuple[int, TrackParameter]] = {
    **{
        ExOpcode.MOD2_CURVE + (lfo - 1) * len(_EX_LFO_SETTINGS) + index: (lfo, setting)
        for lfo in _MORE_LFOS
        for index, setting in enumerate(_EX_LFO_SETTINGS)
    },
    **{
        ExOpcode.MOD2_DELAY + (lfo - 1) * len(_EX_LFO_TIMES) + index: (lfo, setting)
        for lfo in _MORE_LFOS
        for index, setting in enumerate(_EX_LFO_TIMES)
    },
}

_FLOW_COMMANDS = {
    Opcode.WAIT,
    Opcode.LOOP_START,
    Opcode.TEMPO,
    Opcode.TIMEBASE,
    Opcode.TIE,
    Opcode.MONOPHONIC,
    Opcode.NOTE_WAIT,
    Opcode.DAMPER,
    Opcode.MUTE,
}

_CommandRunner = Callable[[Track, Any, bool], bool]
_SimpleRunner = Callable[[Track, int, int, int], None]


class Performer(Protocol):
    tick: int
    time: float
    tracks: list[Track | None]

    def note_on(self, track: Track, key: int, velocity: int, length: int) -> None:
        """Play a note lasting length ticks, or -1 for until released."""

    def release_all(self, track: Track) -> None:
        """Release all notes of a track."""

    def mute(self, track: Track, mode: int) -> None:
        """Mute a track, or unmute it, the way a mute mode says."""

    def open(self, track: Track, position: int) -> None:
        """Start a track at the command at a position."""

    def close(self, track: Track) -> None:
        """Stop a track and release its notes."""

    def change(self, parameter: PlayerParameter, value: int) -> None:
        """Change a value of the player, like the tempo."""

    def move_main_volume(self, value: int, ticks: int) -> None:
        """Move the main volume to a value over some ticks."""

    def report(self, event: Event) -> None:
        """Report an event."""

    def warn(self, track: Track | None, message: str) -> None:
        """List something the game warns about."""


class Interpreter:
    def __init__(
        self,
        items: list[Command | Data],
        positions: Mapping[Command | Data, int],
        dialect: Dialect,
        player: Performer,
        *,
        variables: list[int],
        drawing: Drawing,
    ) -> None:
        self.items = items
        self.positions = positions
        self.dialect = dialect
        self.player = player
        self.variables = variables
        self.drawing = drawing
        self.jumped: set[int] = set()
        self.random_flow = 0
        self.set_variables: set[int] = set()
        self.program_variables: list[int] = []

        self._runners: dict[type[Command], _CommandRunner] = {
            Note: self._run_note,
            Simple: self._run_simple,
            ExCommand: self._run_ex_command,
            Jump: self._run_jump,
            OpenTrack: self._run_jump,
            AllocTrack: self._run_alloc_track,
        }
        self._simple_runners = self._simple_runners_of(dialect)
        self._ex_lfo_commands = _EX_LFO_COMMANDS if dialect.lfos > 1 else {}

    def _simple_runners_of(self, dialect: Dialect) -> dict[int, _SimpleRunner]:
        runners: dict[int, _SimpleRunner] = {
            # The values that can move over time
            Opcode.VOLUME: self._run_volume,
            Opcode.VOLUME2: self._run_volume2,
            Opcode.PAN: self._run_pan,
            Opcode.SURROUND_PAN: self._run_surround_pan,
            Opcode.PITCH_BEND: self._run_pitch_bend,
            Opcode.MAIN_VOLUME: self._run_main_volume,
            # Time, calls and loops
            Opcode.WAIT: self._run_wait,
            Opcode.TEMPO: self._run_tempo,
            Opcode.TIMEBASE: self._run_timebase,
            Opcode.RET: self._run_return,
            Opcode.LOOP_START: self._run_loop_start,
            Opcode.LOOP_END: self._run_loop_end,
            # How the track plays its notes
            Opcode.PRG: self._run_program,
            Opcode.MUTE: self._run_mute,
            Opcode.TIE: self._run_tie,
            Opcode.MONOPHONIC: self._run_monophonic,
            Opcode.NOTE_WAIT: self._run_note_wait,
            Opcode.DAMPER: self._run_damper,
            Opcode.TRANSPOSE: self._run_transpose,
            Opcode.VELOCITY_RANGE: self._run_velocity_range,
            Opcode.PRIO: self._run_priority,
            Opcode.PORTA: self._run_porta,
            Opcode.PORTA_SW: self._run_porta_switch,
            Opcode.PORTA_TIME: self._run_porta_time,
            Opcode.SWEEP_PITCH: self._run_sweep_pitch,
            Opcode.INIT_PAN: self._run_initial_pan,
            Opcode.ATTACK: self._run_attack,
            Opcode.DECAY: self._run_decay,
            Opcode.SUSTAIN: self._run_sustain,
            Opcode.RELEASE: self._run_release,
            Opcode.ENV_HOLD: self._run_hold,
            Opcode.ENV_RESET: self._run_envelope_reset,
            Opcode.PRINTVAR: self._run_printvar,
        }
        runners |= dict.fromkeys(_PARAMETER_COMMANDS, self._run_parameter)
        runners |= dict.fromkeys(_LFO_COMMANDS, self._run_lfo)
        if dialect.lfos > 1:
            runners |= dict.fromkeys(_MORE_LFO_COMMANDS, self._run_lfo)

        if dialect.banks > 1:
            runners[Opcode.BANK_SELECT] = self._run_bank_select

        return runners

    def run_next(self, track: Track) -> bool:
        if track.position >= len(self.items):
            self.player.warn(track, "The track runs past the last command")
            return True

        command = self.items[track.position]
        if isinstance(command, Data):
            self.player.warn(track, "The track runs into bytes that aren't commands")
            return True

        track.position += 1
        runs = track.compare or not command.conditional
        return self._runners[type(command)](track, command, runs)

    #
    # Commands by kind
    #

    def _run_note(self, track: Track, note: Note, runs: bool) -> bool:
        key = note.key + track.transpose
        length = self._value_of(track, note.length, Encoding.VARIABLE_LENGTH, flow=True)
        if not runs:
            return False

        key = min(max(key, 0), MAX_KEY)
        if not track.muted:
            self.player.note_on(track, key, note.velocity, length if length > 0 else -1)

        if track.note_wait:
            self._wait(track, length)
            if length == 0:
                track.waits_for_notes = True

        return False

    def _run_simple(self, track: Track, command: Simple, runs: bool) -> bool:
        opcode = command.opcode
        value = 0
        if command.argument is not None:
            encoding = SIMPLE_ENCODINGS.get(opcode)
            if encoding is not None:
                flow = opcode in _FLOW_COMMANDS
                value = self._value_of(track, command.argument, encoding, flow=flow)

        ticks = 0
        if command.time is not None:
            ticks = s16(self._value_of(track, command.time, Encoding.S16))

        if not runs:
            return False

        if opcode == Opcode.FIN:
            return True

        if opcode == Opcode.PRG and isinstance(command.argument, Variable):
            self._note_program_variable(command.argument.number)
        elif opcode == Opcode.PITCH_BEND:
            track.random_bend = isinstance(command.argument, Random)

        runner = self._simple_runners.get(opcode)
        if runner is not None:
            runner(track, opcode, value, ticks)

        return False

    def _run_jump(self, track: Track, command: Jump | OpenTrack, runs: bool) -> bool:
        if not runs:
            return False

        if command.target is None:
            raise ValueError("A jump of the sequence has no target")

        self.jumped.add(track.number)
        target = self.positions[command.target]
        if isinstance(command, OpenTrack):
            self._open_track(track, command.track, target)
        elif command.opcode == Opcode.CALL:
            if self._push(track, Frame(track.position), "call"):
                track.position = target
        else:
            track.position = target

        return False

    def _run_alloc_track(self, track: Track, command: AllocTrack, runs: bool) -> bool:
        if runs:
            self.player.warn(track, "alloctrack only works at the start of a sequence")

        return False

    def _run_ex_command(self, track: Track, command: ExCommand, runs: bool) -> bool:
        argument = 0
        if command.argument is not None:
            argument = self._value_of(track, command.argument, Encoding.S16, flow=True)

        if not runs:
            return False

        opcode = command.opcode
        lfo_setting = self._ex_lfo_commands.get(opcode)
        if lfo_setting is not None:
            lfo, parameter = lfo_setting
            self._set_lfo(track, lfo, parameter, argument)
        elif opcode == ExOpcode.USERPROC:
            procedure = argument & _U16_MASK
            event = UserProc(
                self.player.tick, self.player.time, track.number, procedure
            )
            self.player.report(event)
        elif command.variable is not None:
            self._run_variable_command(track, opcode, command.variable, argument)

        return False

    def _run_variable_command(self, track: Track, opcode: int, number: int, argument: int) -> None:
        value = self._variable(track, number)
        if value is None:
            return

        comparison = COMPARISONS.get(opcode)
        if comparison is not None:
            track.compare = comparison(value, argument)
        elif opcode == ExOpcode.RANDVAR:
            self._set_variable(track, number, self._random_variable(track, argument))
        else:
            self._set_variable(track, number, calculate(opcode, value, argument))

    #
    # Values that move over time
    #

    def _move(self, track: Track, ramp: Ramp, target: int, ticks: int) -> None:
        ramp.move_to(target, ticks)
        track.ramps_moved = True

    def _volume_ticks(self, ticks: int) -> int:
        return ticks if self.dialect.timed_volumes else 0

    def _run_volume(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        self._move(track, track.volume, value, ticks)

    def _run_volume2(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        self._move(track, track.volume2, value, self._volume_ticks(ticks))

    def _run_pan(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        self._move(track, track.pan, s8(value - PAN_CENTER), ticks)

    def _run_surround_pan(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        self._move(track, track.surround_pan, s8(value), ticks)

    def _run_pitch_bend(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        self._move(track, track.pitch_bend, value, ticks)

    def _run_main_volume(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        self.player.move_main_volume(value, self._volume_ticks(ticks))

    #
    # Time, calls and loops
    #

    def _run_wait(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        self._wait(track, value)

    def _wait(self, track: Track, ticks: int) -> None:
        track.wait = ticks
        if ticks < 0:
            self.player.warn(track, f"A wait of {ticks} ticks stops the track forever")

    def _run_tempo(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        if self.dialect.tempo_wraps:
            tempo = value & _U16_MASK
        else:
            tempo = min(max(value, 0), MAX_TEMPO)

        self.player.change(PlayerParameter.TEMPO, tempo)

    def _run_timebase(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        self.player.change(PlayerParameter.TIMEBASE, value)

    def _run_return(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        while track.stack:
            frame = track.stack.pop()
            if frame.is_loop and self.dialect.marks_loops:
                continue

            if frame.is_loop:
                self.player.warn(track, "ret goes back to the start of a loop")

            self.jumped.add(track.number)
            track.position = frame.position
            return

        self.player.warn(track, "ret without call")

    def _run_loop_start(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        frame = Frame(track.position, is_loop=True, count=value)
        self._push(track, frame, "loop_start")

    def _run_loop_end(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        if not track.stack or not track.stack[-1].is_loop:
            self.player.warn(track, "loop_end without loop_start")
            if not track.stack or self.dialect.marks_loops:
                return

        frame = track.stack[-1]
        if frame.count > 0:
            frame.count -= 1
            if frame.count == 0:
                track.stack.pop()
                return

        self.jumped.add(track.number)
        track.position = frame.position

    def _push(self, track: Track, frame: Frame, command: str) -> bool:
        depth = self.dialect.call_stack_depth
        if len(track.stack) >= depth:
            self.player.warn(track, f"{command} goes deeper than {depth} levels")
            return False

        self.jumped.add(track.number)
        track.stack.append(frame)
        return True

    def _open_track(self, track: Track, number: int, target: int) -> None:
        other = self.player.tracks[number] if 0 <= number < TRACKS else None
        if other is None:
            self.player.warn(track, f"opentrack for track {number}, which isn't allocated")
            return

        if other is track:
            self.player.warn(track, "opentrack for the track itself")
            return

        self.player.close(other)
        self.player.open(other, target)

    #
    # How the track plays its notes
    #

    def _run_program(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        if value <= MAX_PROGRAM:
            track.program = value & MAX_PROGRAM
        else:
            self.player.warn(track, f"Program {value} is too large")

    def _run_bank_select(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        if value < self.dialect.banks:
            track.bank = value
        else:
            self.player.warn(track, f"bank_select picks bank {value}, which doesn't exist")

    def _run_mute(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        self.player.mute(track, value)

    def _run_tie(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        track.tie = value != 0
        self.player.release_all(track)

    def _run_monophonic(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        track.monophonic = value != 0
        if track.monophonic:
            self.player.release_all(track)

    def _run_note_wait(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        track.note_wait = value != 0

    def _run_damper(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        track.damper = value >= DAMPER_ON

    def _run_transpose(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        track.transpose = value

    def _run_velocity_range(
        self, track: Track, opcode: int, value: int, ticks: int
    ) -> None:
        track.velocity_range = value

    def _run_priority(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        track.priority = value

    def _run_porta(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        track.porta_key = (value + track.transpose) & _KEY_MASK
        track.porta = True

    def _run_porta_switch(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        track.porta = value != 0

    def _run_porta_time(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        track.porta_time = value

    def _run_sweep_pitch(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        track.sweep_pitch = value

    def _run_initial_pan(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        track.initial_pan = s8(value - PAN_CENTER)

    def _run_attack(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        track.envelope = track.envelope._replace(attack=value)

    def _run_decay(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        track.envelope = track.envelope._replace(decay=value)

    def _run_sustain(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        track.envelope = track.envelope._replace(sustain=value)

    def _run_release(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        track.envelope = track.envelope._replace(release=value)

    def _run_hold(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        track.envelope = track.envelope._replace(hold=value)

    def _run_envelope_reset(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        track.envelope = Envelope()

    def _run_printvar(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        stored = self._variable(track, value) or 0
        event = PrintVar(
            self.player.tick, self.player.time, track.number, value, stored
        )
        self.player.report(event)

    #
    # Track parameters
    #

    def _run_parameter(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        track.parameters[_PARAMETER_COMMANDS[opcode]] = value
        track.changed = True

    def _run_lfo(self, track: Track, opcode: int, value: int, ticks: int) -> None:
        self._set_lfo(track, 0, _FIRST_LFO_COMMANDS[opcode], value)

    def _set_lfo(self, track: Track, lfo: int, parameter: TrackParameter, value: int) -> None:
        settings = track.lfos[lfo]
        settings[parameter] = value
        other = _OTHER_SPEED.get(parameter)
        if other is not None:
            settings.pop(other, None)
            track.reported.pop((other, lfo), None)

        track.changed = True

    #
    # Values and variables
    #

    def _value_of(
        self,
        track: Track,
        argument: Argument,
        encoding: Encoding,
        *,
        flow: bool = False,
    ) -> int:
        if isinstance(argument, int):
            return argument

        if isinstance(argument, Random):
            low, high = argument.minimum, argument.maximum
            value = self.drawing.between(low, high, track.number)
            if flow:
                self.random_flow += 1
        else:
            stored = self._variable(track, argument.number)
            value = stored if stored is not None else 0

        return cast(value, encoding)

    def _random_variable(self, track: Track, limit: int) -> int:
        self.random_flow += 1
        negative = limit < 0
        if negative:
            limit = s16(-limit)

        value = self.drawing.between(0, limit, track.number)
        return s16(-value if negative else value)

    def _variable(self, track: Track, number: int) -> int | None:
        if number in LOCAL_AND_GLOBAL_VARIABLES:
            return self.variables[number]

        if number in TRACK_VARIABLES and self.dialect.track_variables:
            return track.variables[number - TRACK_VARIABLES.start]

        self.player.warn(track, f"Variable {number} doesn't exist")
        return None

    def _note_program_variable(self, number: int) -> None:
        if (
            number in LOCAL_AND_GLOBAL_VARIABLES
            and number not in self.set_variables
            and number not in self.program_variables
        ):
            self.program_variables.append(number)

    def _set_variable(self, track: Track, number: int, value: int) -> None:
        if number in TRACK_VARIABLES:
            track.variables[number - TRACK_VARIABLES.start] = value
        else:
            self.variables[number] = value
            self.set_variables.add(number)
