"""Describe shared JaiSeq track state and control ramps.

JaiTrack stores the child-track tree and state exposed by native playback. Track paths encode ancestry from the root.
JAudio1 extends this representation with its own register and oscillator fields.
"""

import enum
from dataclasses import dataclass, field
from typing import NamedTuple, Self

from pysar_core.sequence.jaiseq.clock import ticks_per_subframe
from pysar_core.sequence.jaiseq.commands import VOICES
from pysar_core.sequence.jaiseq.registers import Registers
from pysar_core.sequence.voices import Voice

MAX_CHILDREN = 16
CHILD_BITS = 4
STACK_DEPTH = 8
PORTS = 16
FIRST_TRACK = 0x100
DEPTH_1_TRACKS = 0x110
MUSIC_DEPTH = 2
DEFAULT_TEMPO = 120
DEFAULT_TIMEBASE = 48
DEFAULT_LATEST_KEY = 60
DEFAULT_BEND_SENSE = 12
DEFAULT_GATE_RATE = 100
DEFAULT_PROGRAM = 0xF0
DEFAULT_NOTE_ON_PRIORITY = 0x40
DEFAULT_RELEASE_PRIORITY = 0
DEFAULT_MIX = (0x0150, 0x0210, 0x0352, 0x0412, 0x0000, 0x0000)
FILTER_TAPS = 8
UNIT_FILTER = (0x7FFF, *[0] * (FILTER_TAPS - 1))
OSCILLATORS = 2
TIMER_INTERRUPT = 5
TICK_INTERRUPT = 6


class Timed(enum.IntEnum):
    VOLUME = 0
    PITCH = 1
    FX_MIX = 2
    PAN = 3
    DOLBY = 4
    DIST_FILTER = 5


# Parameter defaults must match the native track initialization.
TIMED_DEFAULTS = (1.0, 0.0, 0.0, 0.5, 0.0, 0.0)


def track_number(path: tuple[int, ...]) -> int:
    depth = len(path)
    if depth == MUSIC_DEPTH:
        return path[0] << CHILD_BITS | path[1]

    if depth == 0:
        return FIRST_TRACK

    if depth == 1:
        return DEPTH_1_TRACKS | path[0]

    number = 1
    for index in path:
        number = number << CHILD_BITS | index

    return number


@dataclass(slots=True)
class Mover:
    value: float
    target: float
    ticks: int = 0

    @property
    def moving(self) -> bool:
        return self.ticks > 0

    def state(self) -> tuple[float, float, int]:
        return self.value, self.target, self.ticks


def _movers() -> list[Mover]:
    return [Mover(value, value) for value in TIMED_DEFAULTS]


class Combined(NamedTuple):
    volume: float = 1.0
    pitch: float = 0.0
    pan: float = 0.5
    fx_mix: float = 0.0
    dolby: float = 0.0


@dataclass(eq=False, slots=True)
class JaiTrack:
    # Each path component selects a child of the preceding track.
    path: tuple[int, ...]
    parent: Self | None = None
    position: int = 0
    number: int = field(init=False)
    is_open: bool = True
    children: list[Self | None] = field(default_factory=lambda: [None] * MAX_CHILDREN)
    depth: int = 0
    returns: list[int] = field(default_factory=lambda: [0] * STACK_DEPTH)
    counts: list[int] = field(default_factory=lambda: [0] * STACK_DEPTH)
    wait: int = 0
    waits_for_note: bool = False
    interrupt_table: int = 0
    interrupt_mask: int = 0
    interrupts: int = 0
    interrupted_at: int | None = None
    timer_count: int = 0
    timer: int = 0
    timer_interval: int = 0
    registers: Registers = field(default_factory=Registers)
    ports: list[int] = field(default_factory=lambda: [0] * PORTS)
    imports: int = 0
    exports: int = 0
    movers: list[Mover] = field(default_factory=_movers)
    movers_moving: bool = False
    transpose: int = 0
    latest_key: int = DEFAULT_LATEST_KEY
    bend_sense: int = DEFAULT_BEND_SENSE
    gate_rate: int = DEFAULT_GATE_RATE
    skip_samples: int = 0
    bank: int = 0
    program: int = DEFAULT_PROGRAM
    note_on_priority: int = DEFAULT_NOTE_ON_PRIORITY
    release_priority: int = DEFAULT_RELEASE_PRIORITY
    pan_power: float = 1.0
    direct_release: int = 0
    vibrato_depth: float = 0.0
    vibrato_rate: float = 1.0
    tremolo_depth: float = 0.0
    tremolo_rate: float = 1.0
    vibrato_delay: int = 0
    tremolo_delay: int = 0
    envelopes: list[int | None] = field(default_factory=lambda: [None] * OSCILLATORS)
    adsr: tuple[int, int, int, int] | None = None
    envelope_scales: list[float] = field(default_factory=lambda: [1.0] * OSCILLATORS)
    mix: list[int] = field(default_factory=lambda: list(DEFAULT_MIX))
    fir: list[int] = field(default_factory=lambda: list(UNIT_FILTER))
    iir: list[int] = field(default_factory=lambda: list(UNIT_FILTER))
    filter_mode: int = 0
    iir_cutoff: int = -1
    muted: bool = False
    timebase: int = DEFAULT_TIMEBASE
    ticks_per_subframe: float = ticks_per_subframe(DEFAULT_TEMPO, DEFAULT_TIMEBASE)
    tied: bool = False
    slots: list[Voice | None] = field(default_factory=lambda: [None] * VOICES)
    gate_release: int | None = None
    key_sweep: int = 0

    def __post_init__(self) -> None:
        self.number = track_number(self.path)

    @property
    def is_muted(self) -> bool:
        track: JaiTrack | None = self
        while track is not None:
            if track.muted:
                return True

            track = track.parent

        return False

    @property
    def transpose_total(self) -> int:
        total = 0
        track: JaiTrack | None = self
        while track is not None:
            total += track.transpose
            track = track.parent

        return total

    def open_children(self) -> list[Self]:
        return [child for child in self.children if child is not None]

    def running_mask(self) -> int:
        children = self.children
        if not any(children):
            return 0

        mask = 0
        for index, child in enumerate(children):
            if child is not None and child.is_open:
                mask |= 1 << index

        return mask

    def combined(self, parent: Combined | None, pan_scale: float) -> Combined:
        movers = self.movers
        volume = movers[Timed.VOLUME].value
        pitch = movers[Timed.PITCH].value * self.bend_sense / 3
        pan = (movers[Timed.PAN].value - 0.5) * self.pan_power * pan_scale
        fx_mix = movers[Timed.FX_MIX].value
        dolby = movers[Timed.DOLBY].value
        if parent is None:
            return Combined(volume * volume, pitch, 0.5 + pan, fx_mix, dolby)

        return Combined(
            parent.volume * volume * volume,
            parent.pitch + pitch,
            parent.pan + pan,
            parent.fx_mix + fx_mix,
            parent.dolby + dolby,
        )

    @property
    def loop_count(self) -> int:
        return self.counts[self.depth - 1] if self.depth else 0

    @property
    def going_on(self) -> bool:
        return self.is_open and not self.stuck

    @property
    def stuck(self) -> bool:
        if not self.waits_for_note:
            return self.wait < 0 and not self.wakes_by_interrupt()

        voice = self.slots[0]
        return voice is not None and voice.ends_at is None and self.gate_release is None

    def wakes_by_interrupt(self) -> bool:
        if self.interrupted_at is not None or self.interrupts & self.interrupt_mask:
            return True

        if self.interrupt_mask >> TICK_INTERRUPT & 1:
            return True

        return bool(self.timer and self.interrupt_mask >> TIMER_INTERRUPT & 1)

    def place(self) -> tuple[object, ...]:
        return self.position, self._stack()

    def flow(self, now: float) -> tuple[object, ...]:
        # Voice duration can resolve a gate wait without executing another command.
        ends: float | None = None
        voice = self.slots[0]
        if self.waits_for_note and voice is not None and voice.ends_at is not None:
            ends = round(voice.ends_at - now, 9)

        return (
            self.position,
            tuple(self.returns[: self.depth]),
            tuple(self.counts),
            self.wait,
            self.waits_for_note,
            self.waits_for_note and voice is not None,
            ends,
            self.interrupt_table,
            self.interrupt_mask,
            self.interrupts,
            self.interrupted_at,
            (self.timer_count, self.timer, self.timer_interval),
            tuple(self.registers.values),
            tuple(self.ports),
            self.imports,
            self.exports,
            self.running_mask(),
        )

    def content(self) -> tuple[object, ...]:
        return (
            self.transpose,
            self.latest_key,
            self.bend_sense,
            self.gate_rate,
            self.skip_samples,
            self.bank,
            self.program,
            self.note_on_priority,
            self.release_priority,
            self.pan_power,
            self.direct_release,
            (self.vibrato_depth, self.vibrato_rate, self.vibrato_delay),
            (self.tremolo_depth, self.tremolo_rate, self.tremolo_delay),
            tuple(self.envelopes),
            self.adsr,
            tuple(self.envelope_scales),
            tuple(self.mix),
            tuple(self.fir),
            tuple(self.iir),
            self.filter_mode,
            self.iir_cutoff,
            self.muted,
            self.tied,
            self.key_sweep,
            tuple([(mover.value, mover.target, mover.ticks) for mover in self.movers]),
            tuple([None if voice is None else voice.key for voice in self.slots]),
        )

    def _stack(self) -> tuple[int, ...]:
        return tuple(self.returns[: self.depth])
