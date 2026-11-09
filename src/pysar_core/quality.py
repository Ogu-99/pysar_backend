"""Choose console-matched rendering or the highest supported quality.

Quality is shared by audio export, encoding and imports. Quality.BEST exports render like playback at the console's
rate and resample the floating-point mix to BEST_RATE in Hz. Elsewhere Quality.BEST dithers and encodes closely.
"""

import enum


class Quality(enum.Enum):
    CONSOLE = "console"
    BEST = "best"


BEST_RATE = 48000
