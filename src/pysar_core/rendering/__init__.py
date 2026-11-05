"""Render Nintendo sounds into PCM audio.

Concrete renderers implement the common Renderer interface. Rendering yields audio in pieces. Playback exposes sample
reads and render_to_end() collects a complete render.
"""

from pysar_core.rendering.audio import Playback, Rendering, render_to_end
from pysar_core.rendering.engine import CHANNELS, SAMPLE_RATE, Renderer
from pysar_core.rendering.instruments import Instruments
from pysar_core.rendering.sequence import SequenceRenderer
from pysar_core.rendering.stream import StreamRenderer
from pysar_core.rendering.wave_sound import WaveSoundRenderer

__all__ = [
    "CHANNELS",
    "SAMPLE_RATE",
    "Instruments",
    "Playback",
    "Renderer",
    "Rendering",
    "SequenceRenderer",
    "StreamRenderer",
    "WaveSoundRenderer",
    "render_to_end",
]
