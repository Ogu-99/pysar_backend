"""Measure loudness the way Alto's AMTA records store it.

measure() returns the highest momentary loudness and the integrated loudness of ITU-R BS.1770 in LUFS. Audio is
resampled to 48 kHz first and every channel counts fully. Blocks are 400 ms long and start every 100 ms while they
start inside the audio. The last ones run past the end into silence, or into the loop again for looping audio. That
matches retail mono records at any rate and stereo ones at 48 kHz. The native module does the filtering.
"""

import math
from array import array
from dataclasses import dataclass

from pysar_core.codec import _loudness
from pysar_core.codec.audio import Audio
from pysar_core.codec.resampling import resampled

RATE = 48000
BLOCK = RATE * 4 // 10
HOP = RATE // 10
# K-weighting at 48 kHz from BS.1770: a high shelf, then a high pass. Each stage is b0, b1, b2, a1, a2.
K_WEIGHTING = (
    1.53512485958697, -2.69169618940638, 1.19839281085285, -1.69065929318241, 0.73248077421585,
    1.0, -2.0, 1.0, -1.99004745483398, 0.99007225036621,
)  # fmt: skip
OFFSET = -0.691
ABSOLUTE_GATE = -70.0
RELATIVE_GATE = -10.0


@dataclass(frozen=True, slots=True)
class Loudness:
    """LUFS values. None for audio that never rises above the absolute gate."""

    momentary_max: float | None
    integrated: float | None


def measure(audio: Audio) -> Loudness:
    audio = resampled(audio, RATE)
    channels = list(audio.channels)
    if audio.loop is not None:
        start, end = audio.loop
        repeats = BLOCK // (end - start) + 1
        channels = [channel[:end] + (channel[start:end] * repeats)[:BLOCK] for channel in channels]
    data = _loudness.block_energies(channels, K_WEIGHTING, BLOCK, HOP)
    blocks = array("d", data).tolist()[: (audio.sample_count + HOP - 1) // HOP]
    loud = [energy for energy in blocks if _lufs(energy) > ABSOLUTE_GATE]
    if not loud:
        return Loudness(None, None)
    gate = _lufs(sum(loud) / len(loud)) + RELATIVE_GATE
    gated = [energy for energy in loud if _lufs(energy) > gate]
    return Loudness(_lufs(max(blocks)), _lufs(sum(gated) / len(gated)))


def _lufs(energy: float) -> float:
    return OFFSET + 10 * math.log10(energy) if energy > 0 else -math.inf
