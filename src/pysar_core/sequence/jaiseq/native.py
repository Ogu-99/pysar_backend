"""Bridge JaiSeq playback to the native interpreter.

NativePlayer owns the common Python playback state around the C core. Generation-specific players supply dialect
settings and track snapshots. setup() initializes shared native tables once before player creation.
"""

import copy
import weakref
from collections.abc import Collection, Iterator
from typing import TYPE_CHECKING, Self

from pysar_core.errors import FormatError
from pysar_core.sequence import events as event_types
from pysar_core.sequence.commands import Command
from pysar_core.sequence.events import EndReason, PlayerParameter, TrackParameter
from pysar_core.sequence.jaiseq import _core
from pysar_core.sequence.jaiseq import clock as jai_clock
from pysar_core.sequence.jaiseq.dialect import JaiDialect, Layout
from pysar_core.sequence.jaiseq.native_tracks import tracks_of
from pysar_core.sequence.jaiseq.stored import Found, read_command
from pysar_core.sequence.jaiseq.tracks import JaiTrack
from pysar_core.sequence.loops import Loop, LoopFinder
from pysar_core.sequence.playing import PlayerWarning
from pysar_core.sequence.voices import VoiceModel

if TYPE_CHECKING:
    from pysar_core.sequence.jaiseq.player import Bytecode

_LAYOUTS = {Layout.OPERANDS: 0, Layout.VARIABLE_LENGTH: 1, Layout.TEXT: 2, Layout.EXTENDED: 3, Layout.CUSTOM: 4}
# Keep this order synchronized with the native TrackParameter enum in core.h.
_REPORTED = (
    TrackParameter.JAI_VOLUME,
    TrackParameter.JAI_PITCH,
    TrackParameter.JAI_PAN,
    TrackParameter.JAI_FX_MIX,
    TrackParameter.JAI_DOLBY,
    TrackParameter.JAI_DIST_FILTER,
    TrackParameter.JAI_VIBRATO_DEPTH,
    TrackParameter.JAI_VIBRATO_RATE,
    TrackParameter.JAI_VIBRATO_DELAY,
    TrackParameter.JAI_TREMOLO_DEPTH,
    TrackParameter.JAI_TREMOLO_RATE,
    TrackParameter.JAI_TREMOLO_DELAY,
    TrackParameter.JAI_IIR_CUTOFF,
    TrackParameter.JAI_MIX,
    TrackParameter.JAI_BEND,
    TrackParameter.JAI_PAN_POWER,
    TrackParameter.JAI_OSC_ROUTE,
)

_set_up = False
_dialects: dict[int, tuple[JaiDialect, tuple[int, ...], bytes]] = {}


def setup() -> None:
    global _set_up
    if _set_up:
        return

    _core.setup(
        {
            "NoteOn": event_types.NoteOn,
            "NoteOff": event_types.NoteOff,
            "TrackChange": event_types.TrackChange,
            "OscillatorChange": event_types.OscillatorChange,
            "PlayerChange": event_types.PlayerChange,
            "TrackStart": event_types.TrackStart,
            "TrackEnd": event_types.TrackEnd,
            "End": event_types.End,
            "Sweep": event_types.Sweep,
            "PlayerWarning": PlayerWarning,
            "track_parameters": _REPORTED,
            "player_parameters": (PlayerParameter.TEMPO, PlayerParameter.TIMEBASE),
            "end_reasons": (EndReason.FINISHED, EndReason.STALLED, EndReason.ENDLESS_NOTES, EndReason.HUNG),
        }
    )
    _set_up = True


def dialect_tables(dialect: JaiDialect) -> tuple[tuple[int, ...], bytes]:
    found = _dialects.get(id(dialect))
    if found is not None and found[0] is dialect:
        return found[1], found[2]

    header = (
        dialect.notes.start,
        dialect.notes.stop,
        dialect.note_offs.start,
        dialect.note_offs.stop,
        dialect.prefixes.start,
        dialect.prefixes.stop,
        dialect.first_opcode,
        dialect.extended_count,
        dialect.variable_length_bytes,
        dialect.printf_buffer,
    )
    info = bytearray()
    for opcode in range(256):
        command = dialect.info(opcode)
        kinds = [int(kind) for kind in command.operands][:8]
        info += bytes([_LAYOUTS[command.layout], len(command.operands)])
        info += bytes(kinds + [0] * (8 - len(kinds)))

    _dialects[id(dialect)] = (dialect, header, bytes(info))
    return header, bytes(info)


def same_operands(dialect: JaiDialect, reference: JaiDialect, opcodes: Collection[int]) -> bool:
    for opcode in opcodes:
        ours, theirs = dialect.info(opcode), reference.info(opcode)
        if len(ours.operands) != len(theirs.operands) or ours.layout != theirs.layout:
            return False

    return True


def number_path(number: object) -> bytes | None:
    if type(number) is not int or number < 0:
        return None

    if number < 0x100:
        return bytes((number >> 4, number & 0x0F))

    if number == 0x100:
        return b""

    if 0x110 <= number < 0x120:
        return bytes((number & 0x0F,))

    digits = f"{number:X}"
    if number < 0x1000 or digits[0] != "1":
        return None

    return bytes(int(digit, 16) for digit in digits[1:])


def muted_paths(muted: Collection[int]) -> list[bytes]:
    paths = [number_path(number) for number in muted]
    return [path for path in paths if path is not None]


def ints(pair: tuple[object, object]) -> bool:
    return type(pair[0]) is int and type(pair[1]) is int


def command_at(code: "Bytecode", position: int) -> Command:
    item = code.items.get(position)
    if isinstance(item, Command):
        return item

    if position in code.decoded:
        found = code.decoded[position]
    else:
        try:
            decoded: Found | None = read_command(memoryview(code.data), position, code.sequence.dialect)
        except FormatError:
            decoded = None

        found = code.decoded[position] = decoded

    return found.command if found is not None else Command()


class NativeLoopFinder(LoopFinder):
    def __init__(self, player: "NativePlayer") -> None:
        # The player keeps its loop finder. A strong reference back would keep
        # a finished player and its native state until a full collection.
        self._player: NativePlayer = weakref.proxy(player)

    @property
    def loop(self) -> Loop | None:
        return self._player.loop

    @loop.setter
    def loop(self, loop: Loop | None) -> None:
        if loop is not None:
            self.adopt(loop)

    @property
    def provisional(self) -> bool:
        return bool(_core.provisional(self._player._native))

    @provisional.setter
    def provisional(self, value: bool) -> None:
        raise AttributeError("provisional loop state is read-only and owned by the native core")

    def adopt(self, loop: Loop) -> None:
        self._player._adopt(loop)

    def played(self, tick: int, events: object) -> None:
        raise TypeError("cannot record events manually for a native sequence player")

    def check(self, *args: object, **settings: object) -> None:
        raise TypeError("cannot run Python loop checks on a native sequence player")


class NativePlayer:
    _native: "_core.Player"
    _random_name = "random"
    code: "Bytecode"
    voice_model: VoiceModel
    ends_reported: bool

    def _native_state(self) -> None:
        self.loops = NativeLoopFinder(self)
        self._warnings: list[PlayerWarning] = []
        self._silences: list[tuple[float, float]] = []
        self._position = _core.position(self._native)
        self._loop_version = 0
        self._loop: Loop | None = None

    @property
    def tick(self) -> int:
        return int(self._position[0])

    @property
    def time(self) -> float:
        return float(self._position[1])

    @property
    def ended(self) -> bool:
        return bool(self._position[2])

    @property
    def tempo(self) -> int:
        return int(self._position[3])

    @property
    def timebase(self) -> int:
        return int(self._position[4])

    @property
    def warnings(self) -> list[PlayerWarning]:
        self._warnings += _core.take_warnings(self._native)
        return self._warnings

    @warnings.setter
    def warnings(self, value: list[PlayerWarning]) -> None:
        self._warnings = value

    @property
    def silences(self) -> list[tuple[float, float]]:
        self._silences += _core.take_silences(self._native)
        return self._silences

    @silences.setter
    def silences(self, value: list[tuple[float, float]]) -> None:
        self._silences = value

    @property
    def loop(self) -> Loop | None:
        version = self._position[5]
        if version != self._loop_version:
            found = _core.loop(self._native)
            self._loop = None if found is None else Loop(*found)
            self._loop_version = version

        return self._loop

    def _adopt(self, loop: Loop) -> None:
        self._loop_version = _core.adopt(
            self._native, loop.start_tick, loop.start_time, loop.end_tick, loop.end_time, loop.exact, loop.random
        )
        self._loop = loop
        self._position = _core.position(self._native)

    @property
    def sounding_until(self) -> float | None:
        until: float | None = _core.sounding_until(self._native)
        return until

    @property
    def held_voices(self) -> list[int]:
        voices: list[int] = _core.held_voices(self._native)
        return voices

    @property
    def unheld_until(self) -> float:
        return float(_core.unheld_until(self._native))

    def events(self) -> Iterator[event_types.Event]:
        while not self.ended:
            yield from self.step()

    def step(self) -> list[event_types.Event]:
        try:
            events: list[event_types.Event] = _core.step(self._native)
        finally:
            self._position = _core.position(self._native)

        return events

    def perform_ticks(self, loops: int, max_ticks: int) -> list[event_types.Event]:
        try:
            events: list[event_types.Event] = _core.perform(self._native, loops, max_ticks)
        finally:
            self._position = _core.position(self._native)

        return events

    def idle_ticks(self, most: int | None = None) -> int:
        return int(_core.idle_ticks(self._native, most))

    def skip(self, ticks: int) -> None:
        try:
            _core.skip(self._native, ticks)
        finally:
            self._position = _core.position(self._native)

    def end_voice(self, number: int, at: float | None = None) -> None:
        _core.end_voice(self._native, number, at)

    def next_tick_times(self) -> Iterator[float]:
        return self._clock_now().times(self.tempo, self.timebase)

    def _clock_now(self) -> jai_clock.JaiClock:
        subframe, accumulator, _ = _core.clock(self._native)
        clock = jai_clock.JaiClock()
        clock.subframe = subframe
        clock.accumulator = accumulator
        clock.time = clock.time_of(subframe)
        return clock

    def state(self) -> object:
        return _core.state(self._native)

    def trace(self, on: bool = True) -> None:
        _core.trace(self._native, on)

    def take_traced(self) -> list[tuple[int, tuple[int, ...], int, int, int, int]]:
        return _core.take_traced(self._native)

    def _tracks_now(self) -> tuple[list[JaiTrack], JaiTrack | None]:
        return tracks_of(_core.tracks(self._native))

    @property
    def tracks(self) -> list[JaiTrack]:
        return self._tracks_now()[0]

    @property
    def root(self) -> JaiTrack | None:
        return self._tracks_now()[1]

    def copy(self) -> Self:
        warnings, silences = self.warnings, self.silences
        made = object.__new__(type(self))
        kind = type(self)
        made.__dict__.update((name, value) for name, value in self.__dict__.items() if not hasattr(kind, name))
        name = self._random_name
        random = copy.deepcopy(getattr(self, name))
        setattr(made, name, random)
        made._native = _core.copy(self._native, random)
        made.loops = NativeLoopFinder(made)
        made._warnings = list(warnings)
        made._silences = list(silences)
        return made


__all__ = [
    "NativeLoopFinder",
    "NativePlayer",
    "command_at",
    "dialect_tables",
    "ints",
    "muted_paths",
    "number_path",
    "same_operands",
    "setup",
]
