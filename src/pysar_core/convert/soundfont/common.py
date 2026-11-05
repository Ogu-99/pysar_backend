"""Translate envelope values and modulation settings for SoundFont conversion.

Export uses these unit conversions. Import chooses the closest game envelope value from the precomputed tables.
DLS conversion shares the pitch units and attack approximation. conversion_warnings() serves both bank formats.

Times use timecents: 1200 units per doubling from one second. Volume levels use centibels: 0.1 dB per unit.
"""

import math

from pysar_core.convert.midi import CC_BRIGHTNESS, CC_MODULATION
from pysar_core.formats.sf2 import GEN_INITIAL_FILTER_FC, GEN_VIB_LFO_TO_PITCH, Modulator
from pysar_core.rendering import Instruments
from pysar_core.rendering.instruments import SEMITONES_PER_OCTAVE
from pysar_core.sequence.commands import FULL_VOLUME
from pysar_core.sounds import envelope
from pysar_core.sounds.oscillators import TABLE_ENVELOPES, left_out

CENTS_PER_SEMITONE = 100
CENTS_PER_OCTAVE = CENTS_PER_SEMITONE * SEMITONES_PER_OCTAVE

MIN_TIMECENTS = -12000
MAX_ATTACK_TIMECENTS = 8000
MAX_HOLD_TIMECENTS = 5000
MAX_FALL_TIMECENTS = 8000
MAX_ATTENUATION = 1440
MAX_SUSTAIN = 1440

MAX_TUNE = 120 * CENTS_PER_SEMITONE

PAN_AMOUNT_RANGE = 500
CENTIBELS_PER_DECADE = 200

FULL_FALL = 1000

# Least-squares fit of a linear attack to the game envelope. Units are milliseconds times -log(attack_factor).
ATTACK_FIT = 5.353

KEY_0_FREQUENCY = 8.176

VIBRATO_FREQUENCY = 6.25
VIBRATO_RATE = round(CENTS_PER_OCTAVE * math.log2(VIBRATO_FREQUENCY / KEY_0_FREQUENCY))

MODULATION_DEPTH = CENTS_PER_SEMITONE

FILTER_OPEN = 13500
LOWEST_CUTOFF = 80
FILTER_CLOSED = round(CENTS_PER_OCTAVE * math.log2(LOWEST_CUTOFF / KEY_0_FREQUENCY))

SOURCE_NOTE_ON_VELOCITY = 2
SOURCE_CONTROLLER = 0x0080
SOURCE_NEGATIVE = 0x0100
SOURCE_BIPOLAR = 0x0200
SOURCE_SWITCH = 0x0C00
LOW_VELOCITY = SOURCE_NEGATIVE | SOURCE_NOTE_ON_VELOCITY
VELOCITY_SWITCH = SOURCE_SWITCH | SOURCE_NOTE_ON_VELOCITY
MODULATION_WHEEL = SOURCE_CONTROLLER | CC_MODULATION
BRIGHTNESS = SOURCE_BIPOLAR | SOURCE_CONTROLLER | CC_BRIGHTNESS

# Disable both SF2 and FluidSynth defaults that close the filter at low velocities.
MODULATORS = (
    Modulator(LOW_VELOCITY, GEN_INITIAL_FILTER_FC, 0),
    Modulator(LOW_VELOCITY, GEN_INITIAL_FILTER_FC, 0, VELOCITY_SWITCH),
    Modulator(MODULATION_WHEEL, GEN_VIB_LFO_TO_PITCH, MODULATION_DEPTH),
    Modulator(BRIGHTNESS, GEN_INITIAL_FILTER_FC, FILTER_OPEN - FILTER_CLOSED),
)


def attack_timecents(attack: int) -> int:
    """Approximate the game's attack as a linear SoundFont attack."""
    return timecents(linear_attack_seconds(attack), MAX_ATTACK_TIMECENTS)


def linear_attack_seconds(attack: int) -> float:
    """Fit a linear attack to the game envelope and return its duration in seconds."""
    factor = envelope.attack_factor(attack)
    milliseconds = ATTACK_FIT / -math.log(factor) if factor > 0 else 0.0
    return milliseconds / envelope.MILLISECONDS_PER_SECOND


def hold_timecents(hold: int) -> int:
    """Convert a game hold value to SoundFont timecents."""
    seconds = envelope.hold_milliseconds(hold) / envelope.MILLISECONDS_PER_SECOND
    return timecents(seconds, MAX_HOLD_TIMECENTS)


def fall_timecents(value: int) -> int:
    """Convert decay or release to the SoundFont time for a 100 dB fall."""
    milliseconds = FULL_FALL / envelope.fall_rate(value)
    seconds = milliseconds / envelope.MILLISECONDS_PER_SECOND
    return timecents(seconds, MAX_FALL_TIMECENTS)


def sustain_centibels(sustain: int) -> int:
    """Convert sustain to attenuation in centibels."""
    return min(max(-envelope.sustain_level(sustain), 0), MAX_SUSTAIN)


def timecents(seconds: float, maximum: int) -> int:
    """Convert seconds to timecents. Nonpositive durations use the minimum supported value."""
    if seconds <= 0:
        return MIN_TIMECENTS

    value = round(CENTS_PER_OCTAVE * math.log2(seconds))
    return min(max(value, MIN_TIMECENTS), maximum)


def conversion_warnings(instruments: Instruments, louder: str) -> list[str]:
    """Describe conversion limits and list affected programs.

    Args:
        louder: Warning text for instruments whose volume exceeds the exported sample's volume.
    """
    found: dict[str, list[int]] = {}
    shaped = False
    for zone in instruments.zones():
        instrument = zone.instrument
        messages = []
        if instrument.volume > FULL_VOLUME:
            messages.append(louder)

        if instrument.oscillators is not None:
            shaped = True
            messages += left_out(instrument.oscillators)

        for message in messages:
            programs = found.setdefault(message, [])
            if zone.program not in programs:
                programs.append(zone.program)

    listed = [f"{message}: {', '.join(map(str, numbers))}" for message, numbers in found.items()]
    return [TABLE_ENVELOPES, *listed] if shaped else listed


ENVELOPE_VALUES = range(envelope.MAX_VALUE + 1)
ATTACKS = [attack_timecents(value) for value in ENVELOPE_VALUES]
HOLDS = [hold_timecents(value) for value in ENVELOPE_VALUES]
FALLS = [fall_timecents(value) for value in ENVELOPE_VALUES]
SUSTAINS = [sustain_centibels(value) for value in ENVELOPE_VALUES]
