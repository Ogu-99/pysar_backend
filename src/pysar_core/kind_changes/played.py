"""Describe one wave and the settings needed to reproduce it.

PlayedWave carries decoded audio through kind conversion. StoredWave identifies reusable source data to avoid encoding
it again. Rendered audio already includes the source playback settings.
"""

from dataclasses import dataclass

from pysar_core.codec.audio import Audio
from pysar_core.model.files import WaveArchive
from pysar_core.rendering.engine import DEFAULT_PAN_CURVE, DEFAULT_PAN_MODE
from pysar_core.sequence.commands import FULL_VOLUME, PAN_CENTER
from pysar_core.sounds.streams import LPF_OPEN
from pysar_core.sounds.wave_sounds import Envelope

FULL_ENVELOPE: Envelope = (127, 0, 127, 127, 127)


@dataclass(frozen=True, slots=True)
class StoredWave:
    wave_archive: WaveArchive
    index: int


@dataclass(frozen=True, slots=True)
class PlayedWave:
    """Describe reusable wave data or rendered audio.

    Args:
        stored: Source wave location. None means the audio needs encoding unless wave_file is provided.
        wave_file: Wave bytes already converted to the target platform.
        pitch: Playback rate divided by the wave's stored sample rate.
        gain: Amplitude multiplier applied with the sound's volume.
        rendered: Whether source playback settings are already baked into the audio.
    """

    audio: Audio
    stored: StoredWave | None = None
    wave_file: bytes | None = None
    pitch: float = 1.0
    gain: float = 1.0
    pan: int = PAN_CENTER
    surround_pan: int = 0
    envelope: Envelope = FULL_ENVELOPE
    lpf_freq: int = LPF_OPEN
    biquad_type: int = 0
    biquad_value: int = 0
    main_send: int = FULL_VOLUME
    fx_sends: tuple[int, ...] = ()
    panning: tuple[int, int] = (DEFAULT_PAN_MODE, DEFAULT_PAN_CURVE)
    rendered: bool = False

    @property
    def filtered(self) -> bool:
        return self.lpf_freq != LPF_OPEN or self.biquad_type != 0
