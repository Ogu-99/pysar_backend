"""Describe JAudio1 track registers and playback snapshots.

Jai1Track extends the shared JaiTrack state with JAudio1 parameters and oscillators. Native playback populates these
snapshots for inspection. Register1 and Timed1 name the engine's generation-specific control fields.
"""

import enum
from dataclasses import dataclass, field

from pysar_core.sequence.jaiseq.jaudio1.oscillators import EMPTY, ENVELOPE, TrackOscillator
from pysar_core.sequence.jaiseq.registers import U8
from pysar_core.sequence.jaiseq.tracks import JaiTrack

REGISTERS = 32
BYTE_REGISTERS = 3
FLAG = 3
BANK_PROGRAM = 6
BEND_SENSE = 7
PAN_ARGUMENTS = 8
PRIORITY = 13
WIDE_FIRST = 16
WIDE_COUNT = 4
PORT_BASE = 0x40
PORTS = 16


class Register1(enum.IntEnum):
    BANK = 0x20
    PROGRAM = 0x21
    AB = 0x22
    XY = 0x23
    WIDE = 0x28
    CHILDREN = 0x2C
    STOPPED = 0x2D
    PRIORITY_LOW = 0x2E
    PRIORITY_HIGH = 0x2F
    LOOP_COUNT = 0x30


DEFAULT_BANK_PROGRAM = 0x00F0
DEFAULT_BEND_SENSE = 0x0C
DEFAULT_PAN_ARGUMENTS = (0, 1, 1, 0x7FFF, 0x4000)
DEFAULT_PRIORITY = 0x40

OWN_VALUES = 1
OWN_REGISTERS = 2
FLAG_SHIFT = 6

MIXED_PAN = 2
TEMPO_TIME = 1

DEFAULT_PAUSE_STATUS = 10

NO_ROUTE = 15
INTERRUPTS = 8


class Timed1(enum.IntEnum):
    VOLUME = 0
    PITCH = 1
    FX_MIX = 2
    PAN = 3
    DOLBY = 4
    DIST_FILTER = 5
    OSC0_WIDTH = 6
    OSC0_RATE = 7
    OSC0_VERTEX = 8
    OSC1_WIDTH = 9
    OSC1_RATE = 10
    OSC1_VERTEX = 11
    IIR0 = 12
    IIR1 = 13
    IIR2 = 14
    IIR3 = 15
    PAUSE_VOLUME = 16
    PAN_DELAY = 17


TIMED_STARTS = {
    Timed1.PITCH: 0.0,
    Timed1.PAN: 0.5,
    Timed1.PAUSE_VOLUME: 0.5,
    Timed1.PAN_DELAY: 0.0,
    Timed1.FX_MIX: 0.0,
    Timed1.DOLBY: 0.0,
    Timed1.IIR1: 0.0,
    Timed1.IIR2: 0.0,
    Timed1.IIR3: 0.0,
    Timed1.DIST_FILTER: 0.0,
}


@dataclass(slots=True)
class TimedParam:
    value: float
    target: float
    duration: float = 0.0
    step: float = 0.0

    @property
    def moving(self) -> bool:
        return self.duration > 0.0

    def state(self) -> tuple[float, float, float, float]:
        return self.value, self.target, self.duration, self.step


def _timed() -> list[TimedParam]:
    starts = [TIMED_STARTS.get(Timed1(index), 1.0) for index in range(len(Timed1))]
    return [TimedParam(value, value) for value in starts]


@dataclass(eq=False, slots=True)
class Jai1Track(JaiTrack):
    regs: list[int] = field(default_factory=lambda: [0] * REGISTERS)
    timed: list[TimedParam] = field(default_factory=_timed)
    flags: int = OWN_VALUES | OWN_REGISTERS
    tempo: int = 120
    tempo_set: bool = False
    accumulator: float = 0.0
    tempo_factor: float = 1.0
    time_relation: int = TEMPO_TIME
    pause_status: int = DEFAULT_PAUSE_STATUS
    final_transpose: int = 0
    last_note: int = 0
    note_flags: int = 0
    gate_mode: bool = False
    note_played: bool = False
    note_ticks: int = 0
    enabled: int = 0
    raised: int = 0
    active: int = 0
    handlers: list[int] = field(default_factory=lambda: [0] * INTERRUPTS)
    saved_position: int = 0
    saved_wait: int = 0
    routes: list[int] = field(default_factory=lambda: [NO_ROUTE, NO_ROUTE])
    oscillators: list[TrackOscillator] = field(default_factory=lambda: [ENVELOPE, EMPTY])
    reported_oscillators: list[TrackOscillator | None] = field(default_factory=lambda: [None, None])

    pan_types: list[int] = field(default_factory=lambda: [MIXED_PAN] * 3)
    parent_pan_types: list[int] = field(default_factory=lambda: [MIXED_PAN] * 3)
    child_mutes: int = 0
    connection: int = 0

    def __post_init__(self) -> None:
        JaiTrack.__post_init__(self)
        regs = self.regs
        regs[BANK_PROGRAM] = DEFAULT_BANK_PROGRAM
        regs[BEND_SENSE] = DEFAULT_BEND_SENSE
        regs[PAN_ARGUMENTS : PAN_ARGUMENTS + 5] = DEFAULT_PAN_ARGUMENTS
        regs[PRIORITY] = DEFAULT_PRIORITY
        self.mirror()

    def mirror(self) -> None:
        regs = self.regs
        self.bank = regs[BANK_PROGRAM] >> 8
        self.program = regs[BANK_PROGRAM] & U8
        self.bend_sense = regs[BEND_SENSE]
        self.note_on_priority = regs[PRIORITY] & U8
        self.release_priority = regs[PRIORITY] >> 8

    def wide(self, index: int) -> int:
        first = WIDE_FIRST + 2 * index
        return self.regs[first] << 16 | self.regs[first + 1]

    def read_direct(self, number: int, stopped: int = 0) -> int:
        regs = self.regs
        if number in (Register1.BANK, Register1.PROGRAM):
            value = regs[BANK_PROGRAM]
            return value >> 8 if number == Register1.BANK else value & U8

        if number == Register1.AB:
            return (regs[0] & U8) << 8 | regs[1] & U8

        if number == Register1.CHILDREN:
            return self.running_mask()

        if number == Register1.STOPPED:
            return stopped

        if number == Register1.LOOP_COUNT:
            return self.counts[self.depth - 1] if self.depth else 0

        if number >= REGISTERS:
            return 0

        value = regs[number]
        return value & U8 if number < BYTE_REGISTERS else value

    def read32(self, number: int, stopped: int = 0) -> int:
        if Register1.WIDE <= number < Register1.WIDE + WIDE_COUNT:
            return self.wide(number - Register1.WIDE)

        if number == Register1.XY:
            return self.regs[4] << 16 | self.regs[5]

        return self.read_direct(number, stopped)

    def exchange(self, number: int, stopped: int = 0) -> int:
        if number < PORT_BASE:
            return self.read32(number, stopped)

        port = number - PORT_BASE
        return self.ports[port] if port < PORTS else 0

    @property
    def flag(self) -> int:
        return self.regs[FLAG]

    @property
    def pan_arguments(self) -> list[int]:
        return self.regs[PAN_ARGUMENTS : PAN_ARGUMENTS + 5]

    @property
    def stuck(self) -> bool:
        if self.tempo_set and self.parent is not None and self.tempo == 0:
            return True

        if not self.waits_for_note:
            return False

        # A zero-length gate note waits for its voice rather than a tick countdown.
        voice = self.slots[0]
        return voice is not None and voice.ends_at is None

    def wakes_by_interrupt(self) -> bool:
        if self.active:
            return False

        if self.raised & self.enabled:
            return True

        if self.enabled >> 7 & 1:
            return True

        return bool(self.timer and self.enabled >> 6 & 1)

    def flow(self, now: float) -> tuple[object, ...]:
        voice = self.slots[0]
        ends: float | None = None
        if self.waits_for_note and voice is not None and voice.ends_at is not None:
            ends = round(voice.ends_at - now, 9)

        return (
            self.position,
            self._stack(),
            tuple(self.counts),
            self.wait,
            self.waits_for_note,
            self.waits_for_note and voice is not None,
            ends,
            (self.enabled, self.raised, self.active, tuple(self.handlers)),
            (self.saved_position, self.saved_wait),
            (self.timer_count, self.timer, self.timer_interval),
            tuple(self.regs),
            tuple(self.ports),
            self.imports,
            self.exports,
            self.running_mask(),
            (self.tempo, self.tempo_set, self.accumulator, self.tempo_factor),
            (self.note_flags, self.gate_mode, self.note_played, self.note_ticks),
            self.final_transpose,
            self.last_note,
        )

    def content(self) -> tuple[object, ...]:
        return (
            self.transpose,
            self.gate_rate,
            self.time_relation,
            self.direct_release,
            self.adsr,
            tuple(self.routes),
            tuple(self.oscillators),
            tuple(self.mix),
            tuple(self.pan_types),
            tuple(self.parent_pan_types),
            self.muted,
            tuple(map(TimedParam.state, self.timed)),
            tuple(None if voice is None else voice.key for voice in self.slots),
        )
