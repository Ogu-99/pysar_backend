"""Describe JAudio1 track oscillators and their initial envelope.

TrackOscillator stores the envelope tables and scaling used by JAudio1 track state. ENVELOPE matches the volume
envelope installed when a track starts. Playback copies this state before applying sequence edits.
"""

from dataclasses import dataclass

from pysar_core.sequence.events import OscillatorTable

TARGET_VOLUME = 0


@dataclass(frozen=True, slots=True)
class TrackOscillator:
    target: int = TARGET_VOLUME
    rate: float = 0.0
    attack: OscillatorTable | None = None
    release: OscillatorTable | None = None
    width: float = 0.0
    vertex: float = 0.0
    release_continues: bool = False


# New JAudio1 tracks use a volume envelope with a ten-tick release.
ENVELOPE = TrackOscillator(TARGET_VOLUME, 1.0, None, ((0, 10, 0), (0x0F, 1, 0)), 1.0, 0.0)
EMPTY = TrackOscillator()
