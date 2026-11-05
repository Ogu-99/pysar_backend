"""Describe timestamped changes produced by sequence playback.

Sequence players emit these immutable records for renderers and playback analysis. Event times are seconds from the
start. Note lengths use sequence ticks. Sweep flags select milliseconds or subframes instead of ticks.
"""

import enum
from dataclasses import dataclass

from pysar_core.sequence.commands import Command


class TrackParameter(enum.Enum):
    VOLUME = enum.auto()
    VOLUME2 = enum.auto()
    PAN = enum.auto()
    SURROUND_PAN = enum.auto()
    PITCH_BEND = enum.auto()
    BEND_RANGE = enum.auto()
    LPF_CUTOFF = enum.auto()
    BIQUAD_TYPE = enum.auto()
    BIQUAD_VALUE = enum.auto()
    MAIN_SEND = enum.auto()
    FX_SEND_A = enum.auto()
    FX_SEND_B = enum.auto()
    FX_SEND_C = enum.auto()
    MOD_DEPTH = enum.auto()
    MOD_SPEED = enum.auto()
    MOD_RANGE = enum.auto()
    MOD_TYPE = enum.auto()
    MOD_DELAY = enum.auto()
    MOD_PHASE = enum.auto()
    MOD_CURVE = enum.auto()
    MOD_PERIOD = enum.auto()
    JAI_VOLUME = enum.auto()
    JAI_PITCH = enum.auto()
    JAI_PAN = enum.auto()
    JAI_FX_MIX = enum.auto()
    JAI_DOLBY = enum.auto()
    JAI_DIST_FILTER = enum.auto()
    JAI_VIBRATO_DEPTH = enum.auto()
    JAI_VIBRATO_RATE = enum.auto()
    JAI_VIBRATO_DELAY = enum.auto()
    JAI_TREMOLO_DEPTH = enum.auto()
    JAI_TREMOLO_RATE = enum.auto()
    JAI_TREMOLO_DELAY = enum.auto()
    JAI_IIR_CUTOFF = enum.auto()
    JAI_MIX = enum.auto()
    JAI_BEND = enum.auto()
    JAI_PAN_POWER = enum.auto()
    JAI_OSC_ROUTE = enum.auto()


JAI_ONE = 0x10000

JAI_PARAMETERS = frozenset(parameter for parameter in TrackParameter if parameter.name.startswith("JAI_"))


class PlayerParameter(enum.Enum):
    TEMPO = enum.auto()
    TIMEBASE = enum.auto()
    MAIN_VOLUME = enum.auto()


@dataclass(frozen=True, slots=True)
class Sweep:
    semitones: float
    length: int
    in_milliseconds: bool = False
    in_subframes: bool = False


class EndReason(enum.Enum):
    FINISHED = enum.auto()
    STALLED = enum.auto()
    ENDLESS_NOTES = enum.auto()
    HUNG = enum.auto()


@dataclass(frozen=True, slots=True)
class Event:
    tick: int
    time: float


@dataclass(frozen=True, slots=True)
class NoteOn(Event):
    track: int
    voice: int
    key: int
    velocity: int
    length: int | None
    program: int
    initial_pan: int
    priority: int
    attack: int | None
    decay: int | None
    sustain: int | None
    release: int | None
    hold: int | None
    sweep: Sweep | None
    continues: bool = False
    bank: int = 0


@dataclass(frozen=True, slots=True)
class NoteOff(Event):
    track: int
    voice: int
    immediate: bool = False
    release: int | None = None
    at: float | None = None


@dataclass(frozen=True, slots=True)
class TrackChange(Event):
    track: int
    parameter: TrackParameter
    value: int
    lfo: int = 0


OscillatorPoint = tuple[int, int, int]
OscillatorTable = tuple[OscillatorPoint, ...]


@dataclass(frozen=True, slots=True)
class OscillatorChange(Event):
    track: int
    slot: int
    target: int
    rate: float
    attack: OscillatorTable | None
    release: OscillatorTable | None
    width: float
    vertex: float
    release_continues: bool = False


@dataclass(frozen=True, slots=True)
class PlayerChange(Event):
    parameter: PlayerParameter
    value: int


@dataclass(frozen=True, slots=True)
class TrackStart(Event):
    track: int
    command: Command


@dataclass(frozen=True, slots=True)
class TrackEnd(Event):
    track: int


@dataclass(frozen=True, slots=True)
class PrintVar(Event):
    track: int
    variable: int
    value: int


@dataclass(frozen=True, slots=True)
class UserProc(Event):
    track: int
    procedure: int


@dataclass(frozen=True, slots=True)
class End(Event):
    reason: EndReason
