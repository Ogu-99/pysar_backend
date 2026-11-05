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


# JAudio1 tracks start with a volume envelope that releases in ten ticks.
ENVELOPE = TrackOscillator(
    TARGET_VOLUME, 1.0, None, ((0, 10, 0), (0x0F, 1, 0)), 1.0, 0.0
)
EMPTY = TrackOscillator()
