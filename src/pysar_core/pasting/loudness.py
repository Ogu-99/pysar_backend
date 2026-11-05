"""Measure gain differences between a source sequence and its converted banks.

gain() compares the RMS level of the first eight seconds rendered by each sound system. It returns an amplitude factor
only when both renders are audible and differ by more than half a decibel. Rendering failures leave gain unchanged.
"""

import math

from pysar_core.codec.audio import Audio
from pysar_core.errors import PysarCoreError
from pysar_core.filesystem import StrPath
from pysar_core.model import SoundArchive
from pysar_core.model.external_files import ExternalFiles
from pysar_core.model.items import Sound
from pysar_core.playback.playing import render

COMPARED_SECONDS = 8.0

CLOSE_DECIBELS = 0.5
DECIBELS_PER_AMPLITUDE = 20


def gain(
    source: SoundArchive, old: Sound, target: SoundArchive, new: Sound, directory: ExternalFiles | StrPath | None = None
) -> float | None:
    """Return the amplitude factor needed to match the source render.

    Return None for silent audio or differences below half a decibel. Unrenderable sequences also return None.
    """
    try:
        before = _loudness(render(source, old, max_seconds=COMPARED_SECONDS, directory=directory))
        after = _loudness(render(target, new, max_seconds=COMPARED_SECONDS))
    except PysarCoreError:
        return None

    if not before or not after:
        return None

    factor = before / after
    if abs(DECIBELS_PER_AMPLITUDE * math.log10(factor)) <= CLOSE_DECIBELS:
        return None

    return factor


def _loudness(audio: Audio) -> float:
    count = audio.sample_count * audio.channel_count
    if not count:
        return 0.0

    total = math.hypot(*(math.hypot(*channel) for channel in audio.channels))
    return total / math.sqrt(count)
