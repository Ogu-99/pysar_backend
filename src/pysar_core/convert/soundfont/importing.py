"""Import SoundFont presets into game banks.

from_soundfont() returns an ImportedBank with decoded waves and warnings about unsupported features.
Preset generators combine with instrument generators. Overlapping layers keep the first zone or linked stereo pair.
"""

from collections.abc import Iterator
from dataclasses import dataclass, field

from pysar_core.binary import Buffer
from pysar_core.codec.audio import Audio, SampleArray
from pysar_core.convert.midi import PROGRAMS_PER_BANK
from pysar_core.convert.soundfont.common import (
    ATTACKS,
    CENTIBELS_PER_DECADE,
    CENTS_PER_OCTAVE,
    CENTS_PER_SEMITONE,
    ENVELOPE_VALUES,
    FALLS,
    HOLDS,
    MIN_TIMECENTS,
    MODULATORS,
    PAN_AMOUNT_RANGE,
    SUSTAINS,
)
from pysar_core.formats import sf2
from pysar_core.formats.sf2 import (
    GEN_ATTACK_VOL_ENV,
    GEN_COARSE_TUNE,
    GEN_DECAY_VOL_ENV,
    GEN_END_ADDRS_COARSE_OFFSET,
    GEN_END_ADDRS_OFFSET,
    GEN_ENDLOOP_ADDRS_COARSE_OFFSET,
    GEN_ENDLOOP_ADDRS_OFFSET,
    GEN_EXCLUSIVE_CLASS,
    GEN_FINE_TUNE,
    GEN_FREQ_VIB_LFO,
    GEN_HOLD_VOL_ENV,
    GEN_INITIAL_ATTENUATION,
    GEN_INSTRUMENT,
    GEN_KEY_RANGE,
    GEN_KEYNUM,
    GEN_OVERRIDING_ROOT_KEY,
    GEN_PAN,
    GEN_RELEASE_VOL_ENV,
    GEN_SAMPLE_ID,
    GEN_SAMPLE_MODES,
    GEN_SCALE_TUNING,
    GEN_START_ADDRS_COARSE_OFFSET,
    GEN_START_ADDRS_OFFSET,
    GEN_STARTLOOP_ADDRS_COARSE_OFFSET,
    GEN_STARTLOOP_ADDRS_OFFSET,
    GEN_SUSTAIN_VOL_ENV,
    GEN_VEL_RANGE,
    GEN_VELOCITY,
    LOOP_CONTINUOUSLY,
    LOOP_UNTIL_RELEASE,
    NO_LOOP,
    SAMPLE_LEFT,
    SAMPLE_RIGHT,
    SAMPLE_ROM,
    signed,
)
from pysar_core.sequence.commands import FULL_VOLUME, MAX_KEY, MIDDLE_C, PAN_CENTER, PAN_RANGE
from pysar_core.sounds import ALL_VALUES, Bank, DecodedWaves, Instrument, Program
from pysar_core.sounds.banks import layered_program, overlap

DEFAULT_ROOT_KEY = MIDDLE_C

NORMAL_SCALE_TUNING = 100

SAMPLE_MODE_BITS = 0b11
COARSE_OFFSET = 32768

MAX_ALTERNATE_ASSIGN = 0xFF

NOT_ADDED = {
    GEN_START_ADDRS_OFFSET,
    GEN_END_ADDRS_OFFSET,
    GEN_STARTLOOP_ADDRS_OFFSET,
    GEN_ENDLOOP_ADDRS_OFFSET,
    GEN_START_ADDRS_COARSE_OFFSET,
    GEN_END_ADDRS_COARSE_OFFSET,
    GEN_STARTLOOP_ADDRS_COARSE_OFFSET,
    GEN_ENDLOOP_ADDRS_COARSE_OFFSET,
    GEN_INSTRUMENT,
    GEN_KEY_RANGE,
    GEN_VEL_RANGE,
    GEN_KEYNUM,
    GEN_VELOCITY,
    GEN_SAMPLE_ID,
    GEN_SAMPLE_MODES,
    GEN_EXCLUSIVE_CLASS,
    GEN_OVERRIDING_ROOT_KEY,
}

NOT_NUMBERS = {GEN_KEY_RANGE, GEN_VEL_RANGE, GEN_INSTRUMENT, GEN_SAMPLE_ID}

DEFAULTS = {
    GEN_ATTACK_VOL_ENV: MIN_TIMECENTS,
    GEN_HOLD_VOL_ENV: MIN_TIMECENTS,
    GEN_DECAY_VOL_ENV: MIN_TIMECENTS,
    GEN_SUSTAIN_VOL_ENV: 0,
    GEN_RELEASE_VOL_ENV: MIN_TIMECENTS,
    GEN_OVERRIDING_ROOT_KEY: -1,
    GEN_SCALE_TUNING: NORMAL_SCALE_TUNING,
}

PLAYED = (NOT_ADDED - {GEN_KEYNUM, GEN_VELOCITY}) | {
    GEN_FREQ_VIB_LFO,
    GEN_PAN,
    GEN_ATTACK_VOL_ENV,
    GEN_HOLD_VOL_ENV,
    GEN_DECAY_VOL_ENV,
    GEN_SUSTAIN_VOL_ENV,
    GEN_RELEASE_VOL_ENV,
    GEN_INITIAL_ATTENUATION,
    GEN_COARSE_TUNE,
    GEN_FINE_TUNE,
    GEN_SCALE_TUNING,
}

LISTED_PRESETS = 5

UNPLAYED_GENERATORS = "unsupported filters and modulation generators are ignored"
UNPLAYED_MODULATORS = "unsupported modulators are ignored"
UNPLAYED_SCALE_TUNING = "scale tuning is fixed at one semitone per key"

Zones = list[sf2.Zone]


@dataclass(slots=True)
class ImportedBank:
    """Store a converted bank and warnings about unsupported playback features."""

    bank: Bank

    warnings: list[str] = field(default_factory=list)


def from_soundfont(data: Buffer) -> ImportedBank:
    """Convert SoundFont presets into a game bank with import warnings."""
    soundfont = sf2.read_sf2(data)
    importer = _Importer(soundfont)
    programs: dict[int, Program | None] = {}
    for preset in soundfont.presets:
        program = preset.bank * PROGRAMS_PER_BANK + preset.preset
        if program in programs:
            importer.warn(f"preset {preset.bank}:{preset.preset} occurs twice. Keeping the first")
            continue

        programs[program] = importer.program(preset)

    if importer.layered:
        layered = list(importer.layered)
        names = ", ".join(layered[:LISTED_PRESETS])
        more = len(layered) - LISTED_PRESETS
        if more > 0:
            names += f" and {more} more"

        importer.warn(f"only the first layer plays in presets: {names}")

    by_number: list[Program | None] = [None] * (max(programs, default=-1) + 1)
    for number, found in programs.items():
        by_number[number] = found

    bank = Bank(by_number, DecodedWaves(importer.waves))
    return ImportedBank(bank, sorted(importer.warnings))


@dataclass(eq=False, slots=True)
class _Layer:
    """Resolve an instrument zone through its preset settings."""

    keys: range
    velocities: range
    sample: int

    values: dict[int, int]


class _Importer:
    """Build programs while sharing decoded waves and collecting warnings."""

    def __init__(self, soundfont: sf2.SoundFont) -> None:
        self.soundfont = soundfont
        self.waves: list[Audio] = []
        self.warnings: set[str] = set()

        self.layered: dict[str, None] = {}

        self.wave_indices: dict[tuple[object, ...], int | None] = {}

        self.label = ""
        self.instruments: dict[tuple[_Layer, ...], Instrument | None] = {}

    def warn(self, message: str) -> None:
        self.warnings.add(message)

    def program(self, preset: sf2.Preset) -> Program | None:
        self.label = f"{preset.bank}:{preset.preset} {preset.name}"
        self.instruments = {}
        return layered_program(list(self._layers(preset)), self._instrument)

    def _instrument(self, layers: list[_Layer]) -> Instrument | None:
        if not layers:
            return None

        playing = self._stereo_pair(layers) or layers[:1]
        if len(layers) > len(playing):
            self.layered[self.label] = None

        key = tuple(playing)
        if key not in self.instruments:
            self.instruments[key] = self._build_instrument(playing)

        return self.instruments[key]

    def _stereo_pair(self, layers: list[_Layer]) -> list[_Layer] | None:
        """Return the first two layers in left-to-right order if their samples form a linked stereo pair."""
        if len(layers) < 2:
            return None

        first, second = layers[:2]
        samples = self.soundfont.samples
        left, right = samples[first.sample], samples[second.sample]
        if left.sample_type & SAMPLE_RIGHT:
            first, second, left, right = second, first, right, left

        is_pair = left.sample_type & SAMPLE_LEFT and right.sample_type & SAMPLE_RIGHT
        if not is_pair or left.sample_link != second.sample:
            return None

        return [first, second]

    def _build_instrument(self, layers: list[_Layer]) -> Instrument | None:
        wave = self._wave(layers)
        if wave is None:
            return None

        values = layers[0].values
        sample = self.soundfont.samples[layers[0].sample]
        root = values[GEN_OVERRIDING_ROOT_KEY]
        if not 0 <= root <= MAX_KEY:
            pitch = sample.original_pitch
            root = pitch if 0 <= pitch <= MAX_KEY else DEFAULT_ROOT_KEY

        coarse, fine = values.get(GEN_COARSE_TUNE, 0), values.get(GEN_FINE_TUNE, 0)
        cents = coarse * CENTS_PER_SEMITONE + fine + sample.pitch_correction
        attenuation = max(values.get(GEN_INITIAL_ATTENUATION, 0), 0)
        volume = round(FULL_VOLUME * 10 ** (-attenuation / CENTIBELS_PER_DECADE))
        exclusive_class = values.get(GEN_EXCLUSIVE_CLASS, 0)

        pan = sum(layer.values.get(GEN_PAN, 0) for layer in layers)
        pan_value = round(PAN_CENTER + pan / PAN_AMOUNT_RANGE * PAN_RANGE)
        return Instrument(
            wave=wave,
            attack=_closest(ATTACKS, values[GEN_ATTACK_VOL_ENV]),
            hold=_closest(HOLDS, values[GEN_HOLD_VOL_ENV]),
            decay=_closest(FALLS, values[GEN_DECAY_VOL_ENV]),
            sustain=_closest(SUSTAINS, values[GEN_SUSTAIN_VOL_ENV]),
            release=_closest(FALLS, values[GEN_RELEASE_VOL_ENV]),
            alternate_assign=min(max(exclusive_class, 0), MAX_ALTERNATE_ASSIGN),
            original_key=root,
            volume=volume,
            pan=min(max(pan_value, 0), PAN_CENTER + PAN_RANGE),
            tune=2 ** (cents / CENTS_PER_OCTAVE),
        )

    def _wave(self, layers: list[_Layer]) -> int | None:
        mode = layers[0].values.get(GEN_SAMPLE_MODES, NO_LOOP) & SAMPLE_MODE_BITS
        loops = mode in (LOOP_CONTINUOUSLY, LOOP_UNTIL_RELEASE)
        samples = self.soundfont.samples
        played = [_addresses(samples[layer.sample], layer.values) for layer in layers]
        key = (loops, *(layer.sample for layer in layers), *played)
        if key not in self.wave_indices:
            self.wave_indices[key] = self._add_wave(layers, loops)

        return self.wave_indices[key]

    def _add_wave(self, layers: list[_Layer], loops: bool) -> int | None:
        channels: list[SampleArray] = []
        loop = None
        rate = 0
        for layer in layers:
            sample = self.soundfont.samples[layer.sample]
            name = sample.sample_name
            if sample.sample_type & SAMPLE_ROM or sample.sample_rate <= 0:
                self.warn(f"sample {name!r} is in ROM or has a nonpositive sample rate {sample.sample_rate}")
                return None

            start, end, loop_start, loop_end = _addresses(sample, layer.values)
            if not 0 <= start < end <= len(self.soundfont.data):
                self.warn(f"sample {name!r} range {start}..{end} is outside {len(self.soundfont.data)} samples")
                return None

            looping = loops and start <= loop_start < loop_end <= end
            if loops and not looping:
                self.warn(f"sample {name!r} has a broken loop {loop_start}..{loop_end}. Playing once")

            if looping and not channels:
                loop = (loop_start - start, loop_end - start)
                end = loop_end

            channels.append(self.soundfont.data[start:end])
            rate = rate or sample.sample_rate

        length = min(len(channel) for channel in channels)
        if loop is not None and loop[1] > length:
            loop = None

        self.waves.append(Audio([channel[:length] for channel in channels], rate, loop))
        return len(self.waves) - 1

    def _layers(self, preset: sf2.Preset) -> Iterator[_Layer]:
        """Resolve local generators against global zones and preset settings.

        Preset amounts add to instrument amounts except for selectors and address fields.
        Key and velocity ranges intersect. Zones with missing instrument or sample references are skipped.
        """
        preset_global, preset_zones = _split_global(preset.zones, GEN_INSTRUMENT)
        preset_defaults = self._values(preset_global)
        instruments = self.soundfont.instruments
        samples = self.soundfont.samples
        for preset_zone in preset_zones:
            preset_values = preset_defaults | self._values(preset_zone)
            number = preset_values.get(GEN_INSTRUMENT)
            if number is None or not 0 <= number < len(instruments):
                self.warn(f"preset {preset.name!r} references missing instrument {number!r}")
                continue

            zones = instruments[number].zones
            instrument_global, instrument_zones = _split_global(zones, GEN_SAMPLE_ID)
            instrument_defaults = DEFAULTS | self._values(instrument_global)
            for zone in instrument_zones:
                values = instrument_defaults | self._values(zone)
                keys = _overlap(preset_values, values, GEN_KEY_RANGE)
                velocities = _overlap(preset_values, values, GEN_VEL_RANGE)
                if not keys or not velocities:
                    continue

                sample = values.get(GEN_SAMPLE_ID)
                if sample is None or not 0 <= sample < len(samples):
                    self.warn(f"preset {preset.name!r} references missing sample {sample!r}")
                    continue

                for generator, amount in preset_values.items():
                    if generator not in NOT_ADDED:
                        values[generator] = values.get(generator, 0) + amount

                if values[GEN_SCALE_TUNING] != NORMAL_SCALE_TUNING:
                    self.warn(UNPLAYED_SCALE_TUNING)

                yield _Layer(keys, velocities, sample, values)

    def _values(self, zone: sf2.Zone | None) -> dict[int, int]:
        if zone is None:
            return {}

        if any(generator not in PLAYED for generator, _ in zone.generators):
            self.warn(UNPLAYED_GENERATORS)

        if any(modulator not in MODULATORS for modulator in zone.modulators):
            self.warn(UNPLAYED_MODULATORS)

        return {
            generator: amount if generator in NOT_NUMBERS else signed(amount) for generator, amount in zone.generators
        }


def _split_global(zones: Zones, last: int) -> tuple[sf2.Zone | None, Zones]:
    """Separate an initial zone without an instrument or sample selector from the remaining zones."""
    if zones and zones[0].get(last) is None:
        return zones[0], zones[1:]

    return None, zones


def _addresses(sample: sf2.Sample, values: dict[int, int]) -> tuple[int, int, int, int]:
    """Apply fine and coarse offsets to exclusive sample and loop bounds."""

    def offset(fine: int, coarse: int) -> int:
        return values.get(fine, 0) + COARSE_OFFSET * values.get(coarse, 0)

    start = offset(GEN_START_ADDRS_OFFSET, GEN_START_ADDRS_COARSE_OFFSET)
    end = offset(GEN_END_ADDRS_OFFSET, GEN_END_ADDRS_COARSE_OFFSET)
    loop_start = offset(GEN_STARTLOOP_ADDRS_OFFSET, GEN_STARTLOOP_ADDRS_COARSE_OFFSET)
    loop_end = offset(GEN_ENDLOOP_ADDRS_OFFSET, GEN_ENDLOOP_ADDRS_COARSE_OFFSET)
    return (sample.start + start, sample.end + end, sample.startloop + loop_start, sample.endloop + loop_end)


def _overlap(first: dict[int, int], second: dict[int, int], generator: int) -> range:
    return overlap(_value_range(first, generator), _value_range(second, generator))


def _value_range(values: dict[int, int], generator: int) -> range:
    return sf2.value_range(values[generator]) if generator in values else ALL_VALUES


def _closest(table: list[int], value: int) -> int:
    return min(ENVELOPE_VALUES, key=lambda index: abs(table[index] - value))
