"""Export game instrument banks as DLS Level 2 collections.

to_dls() writes the bank and its decoded waves. dls_warnings() reports audible conversion limits.
The same warnings are stored in the file comment. Stereo waves use paired regions in one phase group.
"""

import math

from pysar_core.codec.audio import Audio
from pysar_core.convert.downloadable_sounds.common import (
    PAN_SIDE,
    VIBRATO,
    attack_scale,
    fall_scale,
    hold_scale,
    sustain_scale,
    time_scale,
)
from pysar_core.convert.midi import PROGRAMS_PER_BANK
from pysar_core.convert.soundfont.common import (
    CENTIBELS_PER_DECADE,
    CENTS_PER_OCTAVE,
    MAX_ATTENUATION,
    MAX_FALL_TIMECENTS,
    MAX_TUNE,
    conversion_warnings,
)
from pysar_core.convert.soundfont.exporting import DEFAULT_BANK_NAME, IGNORED_RELEASE_SCALE, SOFTWARE
from pysar_core.errors import RenderError
from pysar_core.formats import dls
from pysar_core.formats.dls import (
    CONN_DST_EG1_ATTACKTIME,
    CONN_DST_EG1_DECAYTIME,
    CONN_DST_EG1_HOLDTIME,
    CONN_DST_EG1_RELEASETIME,
    CONN_DST_EG1_SUSTAINLEVEL,
    CONN_DST_PAN,
    F_RGN_OPTION_SELFNONEXCLUSIVE,
    F_WAVELINK_PHASE_MASTER,
    MIDI_MASK,
    SCALE_ONE,
    WAVELINK_CHANNEL_LEFT,
    WAVELINK_CHANNEL_RIGHT,
    Connection,
)
from pysar_core.rendering import CHANNELS, Instruments
from pysar_core.sequence.commands import FULL_VOLUME, PAN_CENTER, PAN_RANGE
from pysar_core.sounds import ALL_VALUES, Instrument, Zone
from pysar_core.sounds.banks import overlap

DRUM_BANK = 128

STEREO_PHASE_GROUP = 1
STEREO_CHANNELS = (WAVELINK_CHANNEL_LEFT, WAVELINK_CHANNEL_RIGHT)

LOUDER = "volume above the sample level is clamped for these programs"


def to_dls(instruments: Instruments, *, name: str = DEFAULT_BANK_NAME) -> bytes:
    """Export a game bank as a DLS Level 2 collection.

    Raises:
        RenderError: If a program exceeds bank 127 and is not a drum kit in bank 128.
    """
    builder = _Builder(instruments)
    zones_by_program: dict[int, list[Zone]] = {}
    for zone in instruments.zones():
        zones_by_program.setdefault(zone.program, []).append(zone)

    warnings = dls_warnings(instruments)
    comment = "\n".join(warnings) if warnings else None
    collection = dls.Collection(name, software=SOFTWARE, comment=comment)
    for program, zones in zones_by_program.items():
        regions = [region for zone in zones for region in builder.regions(zone)]
        if not regions:
            continue

        bank, number = divmod(program, PROGRAMS_PER_BANK)
        drums = bank == DRUM_BANK
        if bank > MIDI_MASK and not drums:
            raise RenderError(f"program {program} exceeds DLS bank 127 and is not in drum bank 128")

        instrument = dls.Instrument(
            f"Program {program}", number, bank_msb=0 if drums else bank, drums=drums, regions=regions
        )
        collection.instruments.append(instrument)

    collection.waves = builder.waves
    return dls.write_dls(collection)


def dls_warnings(instruments: Instruments) -> list[str]:
    """Describe audible conversion limits with the affected program numbers."""
    return conversion_warnings(instruments, LOUDER)


class _Builder:
    """Collect shared waves while converting instrument zones."""

    def __init__(self, instruments: Instruments) -> None:
        self.instruments = instruments
        self.waves: list[dls.Wave] = []

        self.wave_indices: dict[int, list[int]] = {}

    def regions(self, zone: Zone) -> list[dls.Region]:
        """Split a zone into one DLS region per channel.

        MIDI cannot represent keys above 127. Clip DS key ranges to the MIDI range.
        """
        keys = overlap(zone.keys, ALL_VALUES)
        velocities = overlap(zone.velocities, ALL_VALUES)
        if not keys or not velocities:
            return []

        instrument = zone.instrument
        audio = self.instruments.wave(instrument.wave)
        numbers = self._waves(instrument.wave, audio)
        try:
            sample = _wave_sample(instrument, audio)
            articulation = _envelope(instrument, audio)
        except ValueError as error:
            raise RenderError(f"cannot convert program {zone.program} to an instrument bank") from error

        regions = []
        stereo = len(numbers) > 1
        for channel, number in enumerate(numbers):
            pan = (instrument.pan - PAN_CENTER) / PAN_RANGE
            if stereo:
                pan += -1 if channel == 0 else 1

            pan_scale = round(min(max(pan, -1), 1) * PAN_SIDE * SCALE_ONE)
            region = dls.Region(
                keys,
                velocities,
                number,
                options=F_RGN_OPTION_SELFNONEXCLUSIVE,
                key_group=instrument.alternate_assign,
                sample=sample,
                articulation=[*articulation, Connection(destination=CONN_DST_PAN, scale=pan_scale), *VIBRATO],
            )
            if stereo:
                region.channel = STEREO_CHANNELS[channel]
                region.phase_group = STEREO_PHASE_GROUP
                region.link_options = F_WAVELINK_PHASE_MASTER if channel == 0 else 0

            regions.append(region)

        return regions

    def _waves(self, index: int, audio: Audio) -> list[int]:
        numbers = self.wave_indices.get(index)
        if numbers is not None:
            return numbers

        try:
            audio.check()
        except ValueError as error:
            raise RenderError(f"cannot export wave {index} to DLS") from error

        numbers = []
        if audio.sample_count > 0:
            channels = audio.channels[:CHANNELS]
            names = [f"Wave {index}"]
            if len(channels) > 1:
                names = [f"Wave {index} L", f"Wave {index} R"]

            end = audio.sample_count if audio.loop is None else audio.loop[1]
            sample = dls.WaveSample(loop=_loop(audio))
            for name, data in zip(names, channels, strict=True):
                wave = dls.Wave(name, [data[:end]], audio.sample_rate, sample)
                numbers.append(len(self.waves))
                self.waves.append(wave)

        self.wave_indices[index] = numbers
        return numbers


def _loop(audio: Audio) -> tuple[int, int] | None:
    """Convert exclusive loop endpoints to a start and length."""
    if audio.loop is None:
        return None

    start, end = audio.loop
    return start, end - start


def _wave_sample(instrument: Instrument, audio: Audio) -> dls.WaveSample:
    cents = 0
    if 0 < instrument.tune < math.inf:
        cents = round(CENTS_PER_OCTAVE * math.log2(instrument.tune))

    attenuation = 0.0
    if instrument.volume < FULL_VOLUME:
        attenuation = MAX_ATTENUATION
        if instrument.volume > 0:
            ratio = FULL_VOLUME / instrument.volume
            attenuation = min(CENTIBELS_PER_DECADE * math.log10(ratio), MAX_ATTENUATION)

    return dls.WaveSample(
        unity_note=instrument.original_key,
        fine_tune=min(max(cents, -MAX_TUNE), MAX_TUNE),
        attenuation=-round(attenuation * SCALE_ONE),
        loop=_loop(audio),
    )


def _envelope(instrument: Instrument, audio: Audio) -> list[Connection]:
    release = fall_scale(instrument.release)
    if instrument.ignores_note_off and audio.loop is None:
        duration = audio.sample_count / audio.sample_rate
        release = max(release, time_scale(IGNORED_RELEASE_SCALE * duration, MAX_FALL_TIMECENTS))

    times = (
        (CONN_DST_EG1_ATTACKTIME, attack_scale(instrument.attack)),
        (CONN_DST_EG1_HOLDTIME, hold_scale(instrument.hold)),
        (CONN_DST_EG1_DECAYTIME, fall_scale(instrument.decay)),
        (CONN_DST_EG1_SUSTAINLEVEL, sustain_scale(instrument.sustain)),
        (CONN_DST_EG1_RELEASETIME, release),
    )
    return [Connection(destination=destination, scale=scale) for destination, scale in times]
