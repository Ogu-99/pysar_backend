"""Describe sounds that play a single wave.

WaveSoundData pairs playback entries with their shared wave collection. An entry with no wave is silent.
"""

from dataclasses import dataclass

from pysar_core.sequence.commands import FULL_VOLUME, PAN_CENTER
from pysar_core.sequence.tracks import MAX_ENVELOPE
from pysar_core.sounds.streams import LPF_OPEN
from pysar_core.sounds.waves import Waves

Envelope = tuple[int, int, int, int, int]


@dataclass(frozen=True, slots=True)
class WaveSoundEntry:
    wave: int | None
    envelope: Envelope = (MAX_ENVELOPE, 0, MAX_ENVELOPE, MAX_ENVELOPE, MAX_ENVELOPE)
    pitch: float = 1.0
    pan: int = PAN_CENTER
    surround_pan: int = 0
    lpf_freq: int = LPF_OPEN
    biquad_type: int = 0
    biquad_value: int = 0
    main_send: int = FULL_VOLUME
    fx_sends: tuple[int, ...] = ()


@dataclass(slots=True)
class WaveSoundData:
    entries: list[WaveSoundEntry]
    waves: Waves
