"""Export game instrument banks as SoundFont 2 files.

to_soundfont() writes presets and decoded samples. soundfont_warnings() reports audible conversion limits.
The file comment stores those warnings. Short loops are repeated to satisfy SoundFont loop margins.
"""

import math
from array import array

from pysar_core.codec.audio import Audio, SampleArray
from pysar_core.convert.midi import PROGRAMS_PER_BANK
from pysar_core.convert.soundfont.common import (
    CENTIBELS_PER_DECADE,
    CENTS_PER_OCTAVE,
    CENTS_PER_SEMITONE,
    MAX_ATTENUATION,
    MAX_FALL_TIMECENTS,
    MAX_TUNE,
    MODULATORS,
    PAN_AMOUNT_RANGE,
    VIBRATO_RATE,
    attack_timecents,
    conversion_warnings,
    fall_timecents,
    hold_timecents,
    sustain_centibels,
    timecents,
)
from pysar_core.errors import RenderError
from pysar_core.formats import sf2
from pysar_core.formats.sf2 import (
    GEN_ATTACK_VOL_ENV,
    GEN_COARSE_TUNE,
    GEN_DECAY_VOL_ENV,
    GEN_EXCLUSIVE_CLASS,
    GEN_FINE_TUNE,
    GEN_FREQ_VIB_LFO,
    GEN_HOLD_VOL_ENV,
    GEN_INITIAL_ATTENUATION,
    GEN_INSTRUMENT,
    GEN_KEY_RANGE,
    GEN_OVERRIDING_ROOT_KEY,
    GEN_PAN,
    GEN_RELEASE_VOL_ENV,
    GEN_SAMPLE_ID,
    GEN_SAMPLE_MODES,
    GEN_SUSTAIN_VOL_ENV,
    GEN_VEL_RANGE,
    LOOP_CONTINUOUSLY,
    SAMPLE_LEFT,
    SAMPLE_PADDING,
    SAMPLE_RIGHT,
)
from pysar_core.rendering import CHANNELS, Instruments
from pysar_core.sequence.commands import FULL_VOLUME, PAN_CENTER, PAN_RANGE
from pysar_core.sounds import Zone

SOFTWARE = "pysar_core"
DEFAULT_BANK_NAME = "Bank"

LOOP_MARGIN = 8
MIN_LOOP_LENGTH = 32

# Keep note-off attenuation below 1 dB until a non-looping sample ends.
IGNORED_RELEASE_SCALE = 100

_PADDING = array("h", [0]) * SAMPLE_PADDING

LOUDER = "volume above the sample level is clamped for these programs"


def to_soundfont(instruments: Instruments, *, name: str = DEFAULT_BANK_NAME) -> bytes:
    """Export a game bank as a SoundFont 2 file."""
    builder = _Builder(instruments)
    zones_by_program: dict[int, list[Zone]] = {}
    for zone in instruments.zones():
        zones_by_program.setdefault(zone.program, []).append(zone)

    warnings = soundfont_warnings(instruments)
    comment = "\n".join(warnings) if warnings else None
    soundfont = sf2.SoundFont(name, software=SOFTWARE, comment=comment)
    vibrato = (GEN_FREQ_VIB_LFO, sf2.amount(VIBRATO_RATE))
    for program, zones in zones_by_program.items():
        instrument_zones = [sf2.Zone([vibrato], list(MODULATORS))]
        for zone in zones:
            instrument_zones += builder.zones(zone)

        if len(instrument_zones) == 1:
            continue

        title = f"Program {program}"
        bank, number = divmod(program, PROGRAMS_PER_BANK)
        instrument = sf2.Zone([(GEN_INSTRUMENT, len(soundfont.instruments))])
        soundfont.presets.append(sf2.Preset(title, number, bank, [instrument]))
        soundfont.instruments.append(sf2.Instrument(title, instrument_zones))

    soundfont.samples = builder.samples
    soundfont.data = builder.data
    return sf2.write_sf2(soundfont)


def soundfont_warnings(instruments: Instruments) -> list[str]:
    """Describe audible conversion limits with the affected program numbers."""
    return conversion_warnings(instruments, LOUDER)


class _Builder:
    """Collect shared sample data while converting instrument zones."""

    def __init__(self, instruments: Instruments) -> None:
        self.instruments = instruments
        self.data = array("h")
        self.samples: list[sf2.Sample] = []

        self.sample_indices: dict[int, list[int]] = {}

    def zones(self, zone: Zone) -> list[sf2.Zone]:
        """Split a game zone into one SoundFont zone per channel."""
        instrument = zone.instrument
        audio = self.instruments.wave(instrument.wave)
        samples = self._samples(instrument.wave, audio)
        try:
            common = _generators(zone, audio)
        except ValueError as error:
            raise RenderError(f"cannot convert program {zone.program} to an instrument bank") from error

        zones = []
        for channel, sample in enumerate(samples):
            pan = (instrument.pan - PAN_CENTER) / PAN_RANGE
            if len(samples) > 1:
                pan += -1 if channel == 0 else 1

            pan_amount = round(pan * PAN_AMOUNT_RANGE)
            pan_amount = min(max(pan_amount, -PAN_AMOUNT_RANGE), PAN_AMOUNT_RANGE)
            generators = [
                (GEN_KEY_RANGE, sf2.range_amount(zone.keys)),
                (GEN_VEL_RANGE, sf2.range_amount(zone.velocities)),
                (GEN_PAN, sf2.amount(pan_amount)),
                *common,
                (GEN_SAMPLE_ID, sample),
            ]
            zones.append(sf2.Zone(generators))

        return zones

    def _samples(self, index: int, audio: Audio) -> list[int]:
        samples = self.sample_indices.get(index)
        if samples is not None:
            return samples

        try:
            audio.check()
        except ValueError as error:
            raise RenderError(f"cannot export wave {index} to SoundFont") from error

        samples = []
        if audio.sample_count > 0:
            channels = audio.channels[:CHANNELS]
            names = [f"Wave {index}"]
            if len(channels) > 1:
                names = [f"Wave {index} L", f"Wave {index} R"]

            for name, data in zip(names, channels, strict=True):
                samples.append(self._add_sample(name, data, audio))

            if len(samples) > 1:
                left, right = (self.samples[number] for number in samples)
                left.sample_type, left.sample_link = SAMPLE_LEFT, samples[1]
                right.sample_type, right.sample_link = SAMPLE_RIGHT, samples[0]

        self.sample_indices[index] = samples
        return samples

    def _add_sample(self, name: str, data: SampleArray, audio: Audio) -> int:
        start = len(self.data)
        if audio.loop is None:
            self.data += data
            end = len(self.data)
            sample = sf2.Sample(name, start, end, start, end, audio.sample_rate)
        else:
            unrolled, loop_start, loop_end = _unroll(data, *audio.loop)
            self.data += unrolled
            end = len(self.data)
            loop = (start + loop_start, start + loop_end)
            sample = sf2.Sample(name, start, end, *loop, audio.sample_rate)

        self.data += _PADDING
        self.samples.append(sample)
        return len(self.samples) - 1


def _unroll(data: SampleArray, start: int, end: int) -> tuple[SampleArray, int, int]:
    """Repeat a loop to meet SoundFont length and margin requirements.

    Returns:
        The copied sample data and new exclusive loop endpoints. Repetition preserves the loop's period.
    """
    length = end - start
    loop_start = start
    while loop_start < LOOP_MARGIN:
        loop_start += length

    loop_end = loop_start + length
    while loop_end - loop_start < MIN_LOOP_LENGTH:
        loop_end += length

    total = loop_end + LOOP_MARGIN
    unrolled = array("h", data[:end])
    while len(unrolled) < total:
        unrolled += data[start:end]

    return unrolled[:total], loop_start, loop_end


def _generators(zone: Zone, audio: Audio) -> list[tuple[int, int]]:
    instrument = zone.instrument
    numbers = []

    if instrument.volume < FULL_VOLUME:
        attenuation = MAX_ATTENUATION
        if instrument.volume > 0:
            ratio = FULL_VOLUME / instrument.volume
            attenuation = round(CENTIBELS_PER_DECADE * math.log10(ratio))

        numbers.append((GEN_INITIAL_ATTENUATION, min(attenuation, MAX_ATTENUATION)))

    cents = 0
    if 0 < instrument.tune < math.inf:
        cents = round(CENTS_PER_OCTAVE * math.log2(instrument.tune))

    cents = min(max(cents, -MAX_TUNE), MAX_TUNE)
    coarse = int(cents / CENTS_PER_SEMITONE)
    if cents:
        numbers.append((GEN_COARSE_TUNE, coarse))
        numbers.append((GEN_FINE_TUNE, cents - coarse * CENTS_PER_SEMITONE))

    numbers.append((GEN_OVERRIDING_ROOT_KEY, instrument.original_key))
    release = fall_timecents(instrument.release)
    if instrument.ignores_note_off and audio.loop is None:
        duration = audio.sample_count / audio.sample_rate
        slow = timecents(IGNORED_RELEASE_SCALE * duration, MAX_FALL_TIMECENTS)
        release = max(release, slow)

    numbers += [
        (GEN_ATTACK_VOL_ENV, attack_timecents(instrument.attack)),
        (GEN_HOLD_VOL_ENV, hold_timecents(instrument.hold)),
        (GEN_DECAY_VOL_ENV, fall_timecents(instrument.decay)),
        (GEN_SUSTAIN_VOL_ENV, sustain_centibels(instrument.sustain)),
        (GEN_RELEASE_VOL_ENV, release),
    ]
    if instrument.alternate_assign:
        numbers.append((GEN_EXCLUSIVE_CLASS, instrument.alternate_assign))

    if audio.loop is not None:
        numbers.append((GEN_SAMPLE_MODES, LOOP_CONTINUOUSLY))

    return [(generator, sf2.amount(number)) for generator, number in numbers]
