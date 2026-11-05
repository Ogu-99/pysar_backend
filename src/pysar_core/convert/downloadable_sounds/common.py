"""Translate game envelope values into DLS connection scales.

Export uses these scale conversions. Import uses the precomputed tables to choose the nearest game envelope value.
DLS envelopes span 96 dB. Time and pitch units match the SoundFont conversions.
"""

import math

from pysar_core.convert.soundfont.common import (
    CENTS_PER_OCTAVE,
    MAX_ATTACK_TIMECENTS,
    MAX_FALL_TIMECENTS,
    MAX_HOLD_TIMECENTS,
    MIN_TIMECENTS,
    MODULATION_DEPTH,
    VIBRATO_RATE,
    linear_attack_seconds,
)
from pysar_core.formats.dls import (
    CONN_DST_PITCH,
    CONN_DST_VIB_FREQUENCY,
    CONN_DST_VIB_STARTDELAY,
    CONN_SRC_CC1,
    CONN_SRC_VIBRATO,
    SCALE_ONE,
    ZERO_TIME,
    Connection,
)
from pysar_core.sounds import envelope

FULL_FALL = 960
FULL_SUSTAIN = 1000

PAN_SIDE = 500

VIBRATO = (
    Connection(destination=CONN_DST_VIB_FREQUENCY, scale=VIBRATO_RATE * SCALE_ONE),
    Connection(destination=CONN_DST_VIB_STARTDELAY, scale=ZERO_TIME),
    Connection(CONN_SRC_VIBRATO, CONN_SRC_CC1, CONN_DST_PITCH, scale=MODULATION_DEPTH * SCALE_ONE),
)


def attack_scale(attack: int) -> int:
    """Approximate the game's attack as a linear DLS attack."""
    return time_scale(linear_attack_seconds(attack), MAX_ATTACK_TIMECENTS)


def hold_scale(hold: int) -> int:
    """Convert a game hold value to a DLS time scale."""
    seconds = envelope.hold_milliseconds(hold) / envelope.MILLISECONDS_PER_SECOND
    return time_scale(seconds, MAX_HOLD_TIMECENTS)


def fall_scale(value: int) -> int:
    """Convert decay or release to the DLS time for a 96 dB fall."""
    milliseconds = FULL_FALL / envelope.fall_rate(value)
    return time_scale(milliseconds / envelope.MILLISECONDS_PER_SECOND, MAX_FALL_TIMECENTS)


def sustain_scale(sustain: int) -> int:
    """Convert sustain to a 16.16 share of the DLS envelope range."""
    share = 1 + envelope.sustain_level(sustain) / FULL_FALL
    return round(FULL_SUSTAIN * share * SCALE_ONE)


def time_scale(seconds: float, maximum: int) -> int:
    """Convert seconds to a DLS time scale.

    Nonpositive durations use ZERO_TIME. Other durations use the SoundFont range for player compatibility.
    """
    if seconds <= 0:
        return ZERO_TIME

    timecents = min(max(CENTS_PER_OCTAVE * math.log2(seconds), MIN_TIMECENTS), maximum)
    return round(timecents * SCALE_ONE)


def scale_timecents(scale: int) -> float:
    """Decode a time scale. Clamp ZERO_TIME to the minimum supported timecents."""
    return max(scale / SCALE_ONE, MIN_TIMECENTS)


ENVELOPE_VALUES = range(envelope.MAX_VALUE + 1)
ATTACKS = [scale_timecents(attack_scale(value)) for value in ENVELOPE_VALUES]
HOLDS = [scale_timecents(hold_scale(value)) for value in ENVELOPE_VALUES]
FALLS = [scale_timecents(fall_scale(value)) for value in ENVELOPE_VALUES]
SUSTAINS = [sustain_scale(value) / SCALE_ONE for value in ENVELOPE_VALUES]
