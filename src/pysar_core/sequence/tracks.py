"""Store SEQ track controls and note scheduling state.

Track holds the interpreter's mutable state. Ramps update controls over ticks and snapshots support loop detection.
The scheduling functions distinguish finite waits from notes that need an external release.
"""

from dataclasses import dataclass, field
from typing import NamedTuple

from pysar_core.sequence.commands import FULL_VOLUME, MIDDLE_C
from pysar_core.sequence.events import TrackParameter
from pysar_core.sequence.variables import TRACK_VARIABLES, VARIABLE_DEFAULT, divide
from pysar_core.sequence.voices import Voice

DEFAULT_PRIORITY = 64

MAX_VELOCITY = 127

DEFAULT_PORTA_KEY = MIDDLE_C

MAX_ENVELOPE = 127
ENVELOPE_UNSET = 0xFF

_DEFAULT_PARAMETERS = {
    TrackParameter.BEND_RANGE: 2,
    TrackParameter.LPF_CUTOFF: 64,
    TrackParameter.BIQUAD_TYPE: 0,
    TrackParameter.BIQUAD_VALUE: 0,
    TrackParameter.MAIN_SEND: 127,
    TrackParameter.FX_SEND_A: 0,
    TrackParameter.FX_SEND_B: 0,
    TrackParameter.FX_SEND_C: 0,
}

RAMP_PARAMETERS = (
    TrackParameter.VOLUME,
    TrackParameter.VOLUME2,
    TrackParameter.PAN,
    TrackParameter.SURROUND_PAN,
    TrackParameter.PITCH_BEND,
)

DEFAULT_LFO = {
    TrackParameter.MOD_DEPTH: 0,
    TrackParameter.MOD_SPEED: 16,
    TrackParameter.MOD_RANGE: 1,
    TrackParameter.MOD_TYPE: 0,
    TrackParameter.MOD_DELAY: 0,
    TrackParameter.MOD_PHASE: 0,
    TrackParameter.MOD_CURVE: 0,
}


@dataclass(slots=True)
class Ramp:
    origin: int
    target: int
    ticks: int = 0
    counter: int = 0

    @property
    def value(self) -> int:
        if self.counter >= self.ticks:
            return self.target

        return self.origin + divide((self.target - self.origin) * self.counter, self.ticks)

    @property
    def moving(self) -> bool:
        return self.counter < self.ticks

    def move_to(self, target: int, ticks: int) -> None:
        self.origin = self.value
        self.target = target
        self.ticks = ticks
        self.counter = 0

    def update(self) -> None:
        if self.counter < self.ticks:
            self.counter += 1

    def state(self) -> tuple[int, int, int, int]:
        return self.origin, self.target, self.ticks, self.counter


class Envelope(NamedTuple):
    attack: int = ENVELOPE_UNSET
    decay: int = ENVELOPE_UNSET
    sustain: int = ENVELOPE_UNSET
    release: int = ENVELOPE_UNSET
    hold: int = ENVELOPE_UNSET


@dataclass(slots=True)
class Frame:
    position: int
    is_loop: bool = False
    count: int = 0


@dataclass(eq=False, slots=True)
class Track:
    number: int
    is_open: bool = False
    position: int = 0
    stack: list[Frame] = field(default_factory=list)
    wait: int = 0
    waits_for_notes: bool = False
    compare: bool = True
    note_wait: bool = True
    tie: bool = False
    monophonic: bool = False
    muted: bool = False
    porta: bool = False
    damper: bool = False
    program: int = 0
    bank: int = 0
    transpose: int = 0
    velocity_range: int = MAX_VELOCITY
    priority: int = DEFAULT_PRIORITY
    porta_key: int = DEFAULT_PORTA_KEY
    porta_time: int = 0
    sweep_pitch: int = 0
    initial_pan: int = 0
    envelope: Envelope = field(default_factory=Envelope)
    volume: Ramp = field(default_factory=lambda: Ramp(FULL_VOLUME, FULL_VOLUME))
    volume2: Ramp = field(default_factory=lambda: Ramp(FULL_VOLUME, FULL_VOLUME))
    pan: Ramp = field(default_factory=lambda: Ramp(0, 0))
    surround_pan: Ramp = field(default_factory=lambda: Ramp(0, 0))
    pitch_bend: Ramp = field(default_factory=lambda: Ramp(0, 0))
    random_bend: bool = False
    parameters: dict[TrackParameter, int] = field(default_factory=lambda: dict(_DEFAULT_PARAMETERS))
    lfos: list[dict[TrackParameter, int]] = field(default_factory=list)
    variables: list[int] = field(default_factory=lambda: [VARIABLE_DEFAULT] * len(TRACK_VARIABLES))
    voices: list[Voice] = field(default_factory=list)
    reported_ramps: list[int | None] = field(default_factory=lambda: [None] * len(RAMP_PARAMETERS))
    reported: dict[tuple[TrackParameter, int], int] = field(default_factory=dict)
    # Distinguish command changes from ramp-only updates when reporting track parameters.
    changed: bool = True
    ramps_moved: bool = False

    @property
    def ramps(self) -> tuple[Ramp, ...]:
        return self.volume, self.volume2, self.pan, self.surround_pan, self.pitch_bend

    @property
    def ramping(self) -> bool:
        """Report whether any of the track's ramps is still on its way."""
        # Every tick asks this of every track, and most ramps rest. Comparing
        # the counters here is several times faster than asking each ramp.
        for ramp in (self.volume, self.volume2, self.pan, self.surround_pan, self.pitch_bend):
            if ramp.counter < ramp.ticks:
                return True

        return False

    @property
    def going_on(self) -> bool:
        """Report whether this track can advance without external input."""
        return self.is_open and not stuck(self)

    def current_parameters(self) -> dict[tuple[TrackParameter, int], int]:
        """Return parameter values keyed by parameter and LFO index.

        Parameters outside an LFO use index zero.
        """
        values = {(parameter, 0): value for parameter, value in self.parameters.items()}
        for parameter, ramp in zip(RAMP_PARAMETERS, self.ramps, strict=True):
            values[parameter, 0] = ramp.value

        for lfo, settings in enumerate(self.lfos):
            for parameter, value in settings.items():
                values[parameter, lfo] = value

        return values

    def flow(self, now: float) -> tuple[object, ...]:
        pending = tuple(voice.length for voice in self.voices if voice.length > 0 and not voice.released)
        ends: tuple[float | None, ...] = ()
        if self.waits_for_notes:
            ends = tuple(_remaining(voice, now) for voice in self.voices)

        return (
            self.is_open,
            self.position,
            self._stack_state(),
            self.wait,
            self.waits_for_notes,
            self.compare,
            self.note_wait,
            self.tie,
            self.monophonic,
            self.muted,
            self.damper,
            tuple(self.variables),
            pending,
            ends,
            bool(self.voices) and (self.tie or self.monophonic),
        )

    def place(self) -> tuple[object, ...]:
        return self.is_open, self.position, self._stack_state()

    def _stack_state(self) -> tuple[tuple[int, bool, int], ...]:
        return tuple((frame.position, frame.is_loop, frame.count) for frame in self.stack)

    def content(self) -> tuple[object, ...]:
        """Return non-flow state for loop detection."""
        return (
            self.program,
            self.bank,
            self.transpose,
            self.velocity_range,
            self.priority,
            self.porta,
            self.porta_key,
            self.porta_time,
            self.sweep_pitch,
            self.initial_pan,
            self.envelope,
            tuple(ramp.state() for ramp in self.ramps),
            tuple(self.parameters.values()),
            tuple(tuple(settings.items()) for settings in self.lfos),
            tuple(voice.key for voice in self.voices),
        )


def _remaining(voice: Voice, now: float) -> float | None:
    # Ignore rounding noise in control ramps when comparing loop snapshots.
    if voice.ends_at is None:
        return None

    return round(voice.ends_at - now, 9)


def forget(track: Track, voice: Voice) -> None:
    track.voices = [known for known in track.voices if known is not voice]


def held(track: Track, voice: Voice) -> bool:
    return track.damper or voice.info.ignores_note_off


def stuck(track: Track) -> bool:
    """Report whether the track needs an external release or restart."""
    if not track.waits_for_notes:
        return track.wait < 0

    # With no active notes a gate wait resumes on the next tick.
    return bool(track.voices) and all(_never_ends(track, voice) for voice in track.voices)


def idle_ticks(track: Track) -> int | None:
    if track.wait == 0 or track.waits_for_notes:
        return 0

    # Waits and note lengths expire on the tick that decrements their counter to zero.
    idle = track.wait - 1 if track.wait > 0 else None
    for voice in track.voices:
        if voice.released or held(track, voice) or voice.length < 0:
            continue

        if voice.length == 0:
            return 0

        idle = voice.length - 1 if idle is None else min(idle, voice.length - 1)

    if track.ramping:
        return 0

    return idle


def count_down(track: Track, ticks: int) -> None:
    if track.wait > 0:
        track.wait -= ticks

    for voice in track.voices:
        if voice.length > 0:
            voice.length = max(voice.length - ticks, 0)


def _never_ends(track: Track, voice: Voice) -> bool:
    if voice.ends_at is not None:
        return False

    if voice.length < 0:
        return True

    return voice.length == 0 and held(track, voice)
