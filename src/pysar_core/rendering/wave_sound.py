"""Render a single wave-sound entry.

WaveSoundRenderer loads the selected entry and applies its playback settings. Entries without a wave render silence.
"""

from pysar_core.errors import RenderError
from pysar_core.rendering.engine import DEFAULT_PAN_CURVE, DEFAULT_PAN_MODE, Renderer, sound_pan
from pysar_core.rendering.systems import WII, SoundSystem
from pysar_core.sounds import WaveSoundData

VOICE = 0
NOTE_VOLUME = 1.0


class WaveSoundRenderer(Renderer):
    def __init__(
        self,
        data: WaveSoundData,
        index: int,
        *,
        volume: float = 1.0,
        pan_mode: int = DEFAULT_PAN_MODE,
        pan_curve: int = DEFAULT_PAN_CURVE,
        system: SoundSystem = WII,
    ) -> None:
        if not 0 <= index < len(data.entries):
            raise RenderError(f"wave sound entry {index!r} is outside {len(data.entries)} entries")

        super().__init__(volume, pan_mode, pan_curve, system)

        entry = data.entries[index]
        if entry.wave is None:
            return

        self._set_mix(VOICE, entry, entry.main_send)
        self._play_wave(
            VOICE,
            data.waves.audio(entry.wave),
            pitch=entry.pitch,
            volume=NOTE_VOLUME,
            pan=sound_pan(entry.pan),
            envelope=entry.envelope,
        )
