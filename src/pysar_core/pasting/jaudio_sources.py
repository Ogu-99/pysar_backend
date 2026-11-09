"""Make programs copied from JAudio banks sound in other banks as they did in their game.

pasting/programs.py applies at_level() and filtered() before it stores them. Two things set JAudio's sound
apart from the other consoles. Each game mixes its voices at a level of its own, often far below NintendoWare's.
Luigi's Mansion plays about 16 dB quieter. And the JAudio DSP resamples every voice through a fixed low-pass
filter, so waves sound duller than their samples at any pitch. Volumes are scaled by the ratio of the systems'
levels and waves are filtered like the DSP filters them.

Levels are measured by rendering a reference note on each sound system, so game mixer gains count too.
"""

import math
from array import array
from dataclasses import replace
from functools import lru_cache

from pysar_core.codec.audio import Audio, SampleArray
from pysar_core.rendering import SequenceRenderer, render_to_end
from pysar_core.rendering.instruments import Instruments
from pysar_core.rendering.systems import SoundSystem
from pysar_core.sequence.bytecode import Sequence as Code
from pysar_core.sequence.commands import FULL_VOLUME, Note, Opcode, Simple
from pysar_core.sequence.dialect import WII
from pysar_core.sounds.banks import Bank, Instrument, Zone
from pysar_core.sounds.jaudio2_writing import adsr_oscillator
from pysar_core.sounds.oscillators import Oscillators
from pysar_core.sounds.programs import single_zone
from pysar_core.sounds.waves import DecodedWaves

REFERENCE_RATE = 32000
REFERENCE_HERTZ = 500
REFERENCE_AMPLITUDE = 16384
REFERENCE_KEY = 60
REFERENCE_TICKS = 192
# The part of the reference note measured, in seconds, past its attack and before its end
MEASURED = (0.05, 0.25)
TAIL_SECONDS = 0.1
# Level differences below this many decibels leave volumes alone
CLOSE_DECIBELS = 0.5
DECIBELS_PER_AMPLITUDE = 20

# The JAudio DSP's polyphase resampling filter: a Kaiser-windowed sinc of 64 phases with 4 taps each. The constants
# match native/jaudio/jaudio2_tables.c.
PHASES = 64
PHASE_TAPS = 4
FILTER_CUTOFF = 1 / 85
FILTER_BETA = 7.0
BESSEL_TERMS = 30


def at_level(zones: tuple[Zone, ...], source: SoundSystem, target: SoundSystem) -> tuple[tuple[Zone, ...], bool]:
    """Return zones whose volumes play at the source's level on the target, and whether volumes changed."""
    factor = level(source) / level(target)
    if abs(DECIBELS_PER_AMPLITUDE * math.log10(factor)) <= CLOSE_DECIBELS:
        return zones, False

    return tuple(replace(zone, instrument=_louder(zone.instrument, factor)) for zone in zones), True


def filtered(wave: Audio) -> Audio:
    """Return a wave filtered as the JAudio DSP's resampler filters it at any pitch."""
    side, middle, _ = _resampler_taps()
    channels = []
    for samples in wave.channels:
        count = len(samples)
        before = samples[wave.loop[1] - 1] if wave.loop is not None and wave.loop[1] else 0
        made = array("h")
        for index in range(count):
            previous = samples[index - 1] if index else before
            following = samples[index + 1] if index + 1 < count else _after(samples, wave.loop)
            value = round(side * (previous + following) + middle * samples[index])
            made.append(max(-0x8000, min(0x7FFF, value)))

        channels.append(made)

    return Audio(channels, wave.sample_rate, wave.loop)


def _after(samples: SampleArray, loop: tuple[int, int] | None) -> int:
    """Return the sample a wave plays after its last one: its loop start, or silence."""
    return samples[loop[0]] if loop is not None else 0


def _louder(instrument: Instrument, factor: float) -> Instrument:
    shape = instrument.oscillators
    volume = instrument.volume * factor
    if shape is not None:
        shape = replace(shape, volume=shape.volume * factor)
        volume = shape.volume * FULL_VOLUME

    return replace(instrument, volume=max(0, round(volume)), oscillators=shape)


@lru_cache(maxsize=16)
def level(system: SoundSystem) -> float:
    """Return the RMS level of a full-volume, centered reference note rendered on a sound system."""
    instrument = Instrument(0, original_key=REFERENCE_KEY)
    if system.jaudio_voices:
        instrument = replace(instrument, oscillators=Oscillators((adsr_oscillator(instrument),)))

    bank = Bank([single_zone(instrument)], DecodedWaves([_reference_wave()]))
    commands = [Simple(Opcode.PRG, 0), Note(REFERENCE_KEY, 127, REFERENCE_TICKS), Simple(Opcode.FIN)]
    code = Code(list(commands), {"NOTE": commands[0]}, WII)
    audio = render_to_end(
        SequenceRenderer(code, "NOTE", Instruments(bank), system=system, look_ahead=False), tail_seconds=TAIL_SECONDS
    )
    start, end = (round(audio.sample_rate * seconds) for seconds in MEASURED)
    samples = [sample for channel in audio.channels for sample in channel[start:end]]
    return math.sqrt(sum(sample * sample for sample in samples) / max(1, len(samples))) or 1.0


def _reference_wave() -> Audio:
    phase = 2 * math.pi * REFERENCE_HERTZ / REFERENCE_RATE
    samples = array("h", (round(REFERENCE_AMPLITUDE * math.sin(phase * index)) for index in range(REFERENCE_RATE)))
    return Audio([samples], REFERENCE_RATE, (0, REFERENCE_RATE))


@lru_cache(maxsize=1)
def _resampler_taps() -> list[float]:
    """Return a 3-tap filter with the power response the DSP's phases average to at the highest frequency.

    The DSP steps through all its phases as a voice plays. Their average loses most at half the wave's rate.
    """
    count = PHASES * PHASE_TAPS
    prototype = []
    for n in range(count):
        x = n - (count - 1) / 2
        prototype.append(_sinc(FILTER_CUTOFF * x) * _kaiser(x, count - 1))

    total = sum(prototype)
    nyquist = 0.0
    for phase in range(PHASES):
        kernel = [prototype[tap * PHASES + PHASES - 1 - phase] * PHASES / total for tap in range(PHASE_TAPS)]
        nyquist += sum(value * (-1) ** tap for tap, value in enumerate(kernel)) ** 2

    edge = math.sqrt(nyquist / PHASES)
    side = (1 - edge) / 4
    return [side, 1 - 2 * side, side]


def _sinc(x: float) -> float:
    return 1.0 if x == 0 else math.sin(math.pi * x) / (math.pi * x)


def _kaiser(x: float, width: float) -> float:
    t = 2 * x / width
    if not -1 <= t <= 1:
        return 0.0

    return _bessel(FILTER_BETA * math.sqrt(1 - t * t)) / _bessel(FILTER_BETA)


def _bessel(x: float) -> float:
    term = total = 1.0
    for k in range(1, BESSEL_TERMS + 1):
        term *= (x / (2 * k)) ** 2
        total += term

    return total
