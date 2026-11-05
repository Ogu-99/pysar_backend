"""Match playback gain across sound kinds with different panning rules.

volume_factor() compensates for centered waves and rendered mixes. Off-center waves require matching pan settings.
center_gain() measures the native renderer and caches results by sound system and panning settings.
"""

from array import array
from functools import cache

from pysar_core.codec.audio import Audio
from pysar_core.kind_changes.played import PlayedWave
from pysar_core.model import SoundArchive
from pysar_core.model.families import played_value
from pysar_core.model.items import Sound, StreamSound
from pysar_core.rendering import CHANNELS, WaveSoundRenderer
from pysar_core.rendering.engine import DEFAULT_PAN_CURVE, DEFAULT_PAN_MODE
from pysar_core.rendering.systems import SoundSystem
from pysar_core.sequence.commands import PAN_CENTER
from pysar_core.sounds import DecodedWaves, WaveSoundData, WaveSoundEntry

STREAM_PANNING = (DEFAULT_PAN_MODE, DEFAULT_PAN_CURVE)


MEASUREMENT_LEVEL = 0x4000
PCM16_SCALE = 0x8000
MEASURED_FRAMES = 4


def sound_panning(archive: SoundArchive, sound: Sound) -> tuple[int, int]:
    """Return the effective pan mode and curve.

    Streams always use the engine defaults. Other sounds use the settings their archive version actually plays.
    """
    if isinstance(sound, StreamSound):
        return STREAM_PANNING

    pan_mode = played_value(archive, sound, "pan_mode")
    return pan_mode, played_value(archive, sound, "pan_curve")


def volume_factor(played: PlayedWave, target_panning: tuple[int, int], system: SoundSystem) -> float | None:
    """Compute the amplitude multiplier for the target panning settings.

    Returns None when a scalar gain cannot preserve the source panning. Rendered audio receives inverse center gain.
    """
    channels = played.audio.channel_count
    if played.panning == target_panning and not played.rendered:
        return 1.0

    after = center_gain(channels, *target_panning, system)
    if played.rendered and after:
        return 1 / after

    if played.pan != PAN_CENTER or not after:
        return None

    return center_gain(channels, *played.panning, system) / after


@cache
def center_gain(channels: int, pan_mode: int, pan_curve: int, system: SoundSystem) -> float:
    """Measure the fraction of the first input channel reaching the left output at center pan."""
    samples = system.frame_samples * MEASURED_FRAMES
    level = array("h", [MEASUREMENT_LEVEL]) * samples
    silence = array("h", bytes(level.itemsize * samples))
    waves = [level, silence][: min(channels, CHANNELS)]
    audio = Audio(waves, system.output_rate)
    data = WaveSoundData([WaveSoundEntry(0)], DecodedWaves([audio]))
    renderer = WaveSoundRenderer(data, 0, pan_mode=pan_mode, pan_curve=pan_curve, system=system)
    # Measure after the renderer's initial volume ramp has settled.
    output = array("f", renderer.render(MEASURED_FRAMES))
    left = output[-CHANNELS]
    return left * PCM16_SCALE / MEASUREMENT_LEVEL
