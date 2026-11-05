"""Describe how long a sound can play.

Duration carries elapsed seconds and optional loop timing. A missing duration means playback has no known finite end.
"""

from dataclasses import dataclass, field

from pysar_core.sequence.heard_ahead import Ahead


@dataclass(frozen=True, slots=True)
class Duration:
    seconds: float | None
    loop: tuple[float, float] | None = None
    holds: bool = False
    heard: bool = False
    ahead: Ahead | None = field(default=None, compare=False, repr=False)
