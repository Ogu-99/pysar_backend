"""Coordinate native voices and renderer loop boundaries.

Renderer owns the native engine and its loaded waves. Subclasses advance playback in system frames and return
interleaved stereo float32 bytes.
"""

import math
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Protocol

from pysar_core.codec import pcm
from pysar_core.codec.audio import Audio, SampleArray
from pysar_core.errors import RenderError
from pysar_core.rendering import _engine
from pysar_core.rendering.systems import WII, SoundSystem
from pysar_core.sequence.commands import MIDDLE_C, PAN_CENTER, PAN_RANGE
from pysar_core.sequence.events import TrackParameter
from pysar_core.sounds import envelope as envelope_times
from pysar_core.sounds.waves import WaveSummary

if TYPE_CHECKING:
    from pysar_core.rendering._engine import Engine

SAMPLE_RATE = WII.output_rate
FRAME_SAMPLES = WII.frame_samples
CHANNELS = 2
FLOAT_SIZE = 4
DEFAULT_PAN_MODE = 0
DEFAULT_PAN_CURVE = 0
ORIGINAL_KEY = MIDDLE_C

TRACK_PARAMETERS = {parameter: number for number, parameter in enumerate(TrackParameter)}

NO_SWEEP = (0.0, 0, False)

Loops = int | None | Callable[[], int | None]


class Filters(Protocol):
    @property
    def lpf_freq(self) -> int: ...

    @property
    def biquad_type(self) -> int: ...

    @property
    def biquad_value(self) -> int: ...


@dataclass(frozen=True, slots=True)
class NoteLoop:
    sample_rate: float
    loop_start: int
    sample_count: int
    pitch: float
    settled: float
    position: float = 0.0

    @property
    def seconds(self) -> float:
        return (self.sample_count - self.loop_start) / self._rate

    @property
    def end(self) -> float:
        return (self.sample_count - self.position) / self._rate

    def end_of_pass(self, loops: int) -> float:
        length = self.seconds
        end = self.end
        unsettled = math.ceil(max(self.settled - end, 0) / length) if length else 0
        return end + (unsettled + loops) * length

    def retuned(self, elapsed: float, pitch: float) -> "NoteLoop | None":
        if pitch <= 0:
            return None

        position = self.position + elapsed * self._rate
        length = self.sample_count - self.loop_start
        if position >= self.sample_count and length > 0:
            position = self.loop_start + (position - self.loop_start) % length

        settled = self.settled - elapsed
        return replace(self, pitch=pitch, position=position, settled=settled)

    @property
    def _rate(self) -> float:
        return self.sample_rate * self.pitch


@dataclass(frozen=True, slots=True)
class LoopPass:
    start: int
    end: int
    exact: bool


class Renderer:
    def __init__(self, volume: float, pan_mode: int, pan_curve: int, system: SoundSystem) -> None:
        self.system = system
        self.frame = 0
        self.stopped = False
        self.stopped_frame: int | None = None
        self._looping: dict[int, tuple[int, NoteLoop]] = {}
        self._held_from = 0
        self._engine = new_engine(system, volume, pan_mode, pan_curve)
        self._frame_size = system.frame_samples * CHANNELS * FLOAT_SIZE
        self._sounding: set[int] = set()

    @property
    def finished(self) -> bool:
        return not self._sounding

    def render(self, frames: int) -> bytes:
        return self._render(frames, until_silent=True)

    def play(self, loops: "Loops", last_frame: int | None) -> Generator[bytes, None, LoopPass | None]:
        yield from ()
        return None

    def load(self) -> None:
        """Load resources before rendering. Repeated calls leave existing engine state intact."""

    def take_time(self) -> None:
        """Finish looking ahead before each decision that depends on it.

        A sequence looks ahead to find where its held notes start to repeat.
        Without this call it does so in short time slices, which keeps a
        live preview responsive. On a busy machine a slice can run out, and
        the repeat is then found a frame later. Call this before rendering to
        a file, so that the audio comes out the same every time.
        """

    def loop_end(self, loops: int) -> int | None:
        return self.held_loop_end(loops)

    def held_loop_end(self, loops: int, held_from: int | None = None) -> int | None:
        going = self._going_round(held_from)
        if going is None:
            return None

        first, end_of_pass, _ = going
        return first + self.system.frames_in(end_of_pass(loops))

    def loop_samples(self, loops: int) -> int | None:
        going = self._going_round()
        if going is None:
            return None

        return round(going[2] * self.system.sample_rate)

    def _going_round(self, held_from: int | None = None) -> tuple[int, Callable[[int], float], float] | None:
        # Use the latest first pass until held notes begin. After that the longest loop controls repetition.
        if not self._looping:
            return None

        frames_in = self.system.frames_in

        def first_end(note: tuple[int, NoteLoop]) -> tuple[int, float]:
            first, loop = note
            return first + frames_in(loop.end_of_pass(0)), loop.seconds

        first, loop = max(self._looping.values(), key=first_end)
        longest = max(each.seconds for _, each in self._looping.values())
        if held_from is None:
            held_from = self._held_from

        if held_from <= first_end((first, loop))[0] or longest <= 0:
            return first, loop.end_of_pass, loop.seconds

        def from_hold(loops: int) -> float:
            return (loops + 1) * longest

        return held_from, from_hold, longest

    def stop(self) -> None:
        self._mark_stopped()
        for voice in self._sounding:
            _engine.release(self._engine, voice)

    def _mark_stopped(self) -> None:
        if not self.stopped and not self.finished:
            self.stopped_frame = self.frame

        self.stopped = True

    def _render(self, frames: int, *, until_silent: bool) -> bytes:
        audio, ended = _engine.render(self._engine, frames, until_silent)
        self.frame += len(audio) // self._frame_size
        for voice in ended:
            self._sounding.discard(voice)
            self._looping.pop(voice, None)
            self._ended(voice)

        return audio

    def _set_mix(self, voice: int, filters: Filters, main_send: int) -> None:
        settings = {
            TrackParameter.LPF_CUTOFF: filters.lpf_freq,
            TrackParameter.BIQUAD_TYPE: filters.biquad_type,
            TrackParameter.BIQUAD_VALUE: filters.biquad_value,
            TrackParameter.MAIN_SEND: main_send,
        }
        with file_values():
            for parameter, value in settings.items():
                number = TRACK_PARAMETERS[parameter]
                _engine.set_track(self._engine, voice, number, value)

    def _play_wave(
        self,
        voice: int,
        audio: Audio,
        *,
        pitch: float,
        volume: float,
        pan: float,
        envelope: tuple[int, int, int, int, int],
    ) -> None:
        with file_values():
            waves = add_wave(self._engine, audio)
            started = _engine.note_on(
                self._engine, voice, voice, waves, ORIGINAL_KEY, ORIGINAL_KEY, pitch, volume, pan, envelope, NO_SWEEP
            )

        if started:
            self._sounding.add(voice)
            self._remember_loop(voice, audio, pitch, envelope)

    def _remember_loop(
        self,
        voice: int,
        audio: Audio,
        pitch: float,
        envelope: tuple[int, int, int, int, int],
        *,
        settled: float | None = None,
    ) -> None:
        clock = self.system.envelope_seconds
        loop = note_loop(audio, pitch, envelope, settled=settled, envelope_seconds=clock)
        if loop is not None:
            self._looping[voice] = self.frame, loop

    def _retune_loop(self, voice: int, pitch: float) -> None:
        looping = self._looping.get(voice)
        if looping is None:
            return

        first, loop = looping
        elapsed = (self.frame - first) * self.system.frame_seconds
        retuned = loop.retuned(elapsed, pitch)
        if retuned is None:
            del self._looping[voice]
        else:
            self._looping[voice] = self.frame, retuned

    def _ended(self, voice: int) -> None:
        pass


def loops_now(loops: Loops) -> int | None:
    return loops() if callable(loops) else loops


def new_engine(
    system: SoundSystem, volume: float = 1.0, pan_mode: int = DEFAULT_PAN_MODE, pan_curve: int = DEFAULT_PAN_CURVE
) -> "Engine":
    return _engine.new(
        volume=volume,
        pan_mode=pan_mode,
        pan_curve=pan_curve,
        sample_rate=system.sample_rate,
        frame_samples=system.frame_samples,
        update_milliseconds=system.update_milliseconds,
        ramps_envelope=system.ramps_envelope,
        stops_when_envelope_silent=system.stops_when_envelope_silent,
        smooth_lfo=system.smooth_lfo,
        filters_follow_pitch=system.filters_follow_pitch,
        biquad_needs_value=system.biquad_needs_value,
        known_resampling_filters=system.known_resampling_filters,
        sinc_resampling=system.sinc_resampling,
        jaudio2_voices=system.jaudio2_voices,
        jaudio1_voices=system.jaudio1_voices,
        input_gain=system.input_gain,
        output_gain=system.output_gain,
        tracks=system.tracks,
        stop_release=system.oscillator_stop_release,
    )


@contextmanager
def file_values() -> Iterator[None]:
    try:
        yield
    except ValueError as error:
        raise RenderError("cannot render the sound parameters") from error


def add_wave(engine: "Engine", audio: Audio) -> tuple[int, ...]:
    loop_start = _loop_start(audio)
    with file_values():
        return tuple(
            _engine.add_wave(engine, channel, audio.sample_rate, loop_start) for channel in audio.channels[:CHANNELS]
        )


def note_loop(
    wave: Audio | WaveSummary,
    pitch: float,
    envelope: tuple[int, int, int, int, int],
    *,
    settled: float | None = None,
    envelope_seconds: float = 1.0,
) -> NoteLoop | None:
    """Describe how a note of a looping wave repeats.

    Returns None for a wave that plays once. A wave's summary gives the same
    result as its decoded audio.
    """
    start = wave.loop_start if isinstance(wave, WaveSummary) else _loop_start(wave)
    if start is None or pitch <= 0:
        return None

    if settled is None:
        attack, hold, decay, sustain, _ = envelope
        settle = envelope_times.settle_milliseconds(attack, hold, decay, sustain)
        settled = settle / envelope_times.MILLISECONDS_PER_SECOND * envelope_seconds

    return NoteLoop(wave.sample_rate, start, wave.sample_count, pitch, settled)


def _loop_start(audio: Audio) -> int | None:
    return audio.loop[0] if audio.loop is not None else None


def sound_pan(pan: int) -> float:
    if pan == 0:
        return -1.0

    return (max(pan, 2) - PAN_CENTER) / PAN_RANGE


def to_pcm16(audio: bytes) -> SampleArray:
    return pcm.decode_float(audio, FLOAT_SIZE, pcm.NATIVE_ORDER)
