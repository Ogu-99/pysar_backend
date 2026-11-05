"""Choose console-matched rendering or the highest supported quality.

Quality is shared by playback and audio export. BEST_RATE is the output sample rate in Hz for best-quality rendering.
"""

import enum


class Quality(enum.Enum):
    CONSOLE = "console"
    BEST = "best"


BEST_RATE = 48000
