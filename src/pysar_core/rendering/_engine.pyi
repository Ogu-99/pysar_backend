"""Native voice-engine contracts.

Renderer owns engine capsules and loads their wave and oscillator resources. Audio output is stereo float32 bytes.
"""

from collections.abc import Sequence
from typing import NewType

from typing_extensions import Buffer

Engine = NewType("Engine", object)

def new(
    volume: float = 1.0,
    pan_mode: int = 0,
    pan_curve: int = 0,
    sample_rate: float = 32000.0,
    frame_samples: int = 96,
    update_milliseconds: int = 3,
    ramps_envelope: bool = True,
    stops_when_envelope_silent: bool = False,
    smooth_lfo: bool = False,
    filters_follow_pitch: bool = False,
    biquad_needs_value: bool = False,
    known_resampling_filters: bool = False,
    sinc_resampling: bool = False,
    jaudio2_voices: bool = False,
    jaudio1_voices: bool = False,
    input_gain: float = 1.0,
    output_gain: float = 1.0,
    tracks: int = 16,
    stop_release: int = 0,
) -> Engine: ...
def add_wave(engine: Engine, samples: Buffer, sample_rate: int, loop_start: int | None = None) -> int: ...
def note_on(
    engine: Engine,
    voice: int,
    track: int,
    waves: tuple[int, ...],
    key: int,
    original_key: int,
    tune: float,
    volume: float,
    pan: float,
    envelope: tuple[int, ...],
    sweep: tuple[float, int, bool],
    interpolation: int = 0,
    /,
) -> bool: ...
def continue_note(
    engine: Engine, voice: int, key: int, volume: float, envelope: tuple[int, ...], sweep: tuple[float, int, bool], /
) -> None: ...
def add_table(engine: Engine, points: Buffer, /) -> int: ...
def set_oscillators(
    engine: Engine,
    voice: int,
    oscillators: tuple[tuple[int, float, int, int, float, float], ...],
    direct_release: int = 0,
    /,
) -> bool: ...
def set_track_oscillator(
    engine: Engine, track: int, slot: int, oscillator: tuple[int, float, int, int, float, float], /
) -> None: ...
def end_track(engine: Engine, track: int, /) -> None: ...
def release(engine: Engine, voice: int, release: int = -1, /) -> None: ...
def stop(engine: Engine, voice: int, /) -> None: ...
def set_track(engine: Engine, track: int, parameter: int, value: int, lfo: int = 0, /) -> None: ...
def set_main_volume(engine: Engine, value: int, /) -> None: ...
def tick(engine: Engine, /) -> None: ...
def ticks_sweep(engine: Engine, /) -> bool: ...
def sounding(engine: Engine, /) -> int: ...
def jaudio2_tables() -> tuple[bytes, bytes, bytes]: ...
def jaudio1_tables() -> tuple[bytes, bytes, bytes]: ...
def render(engine: Engine, frames: int, until_silent: bool = False, /) -> tuple[bytes, list[int]]: ...
def mix_float(parts: Sequence[tuple[Buffer, float, float]], samples: int, /) -> bytes: ...
