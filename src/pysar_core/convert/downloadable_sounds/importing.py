"""Import DLS instruments into game banks.

from_dls() returns an ImportedBank with decoded waves and warnings about unsupported features.
Overlapping regions use the first layer unless the first two regions form a stereo pair.
"""

from dataclasses import dataclass

from pysar_core.binary import Buffer
from pysar_core.codec.audio import Audio, SampleArray
from pysar_core.convert.downloadable_sounds.common import (
    ATTACKS,
    ENVELOPE_VALUES,
    FALLS,
    FULL_SUSTAIN,
    HOLDS,
    PAN_SIDE,
    SUSTAINS,
    VIBRATO,
    scale_timecents,
)
from pysar_core.convert.downloadable_sounds.exporting import DRUM_BANK
from pysar_core.convert.midi import PROGRAMS_PER_BANK
from pysar_core.convert.soundfont.common import CENTIBELS_PER_DECADE, CENTS_PER_OCTAVE, MIN_TIMECENTS
from pysar_core.convert.soundfont.importing import (
    DEFAULT_ROOT_KEY,
    LISTED_PRESETS,
    MAX_ALTERNATE_ASSIGN,
    UNPLAYED_GENERATORS,
    UNPLAYED_MODULATORS,
    UNPLAYED_SCALE_TUNING,
    ImportedBank,
)
from pysar_core.formats import dls
from pysar_core.formats.dls import (
    CONN_DST_EG1_ATTACKTIME,
    CONN_DST_EG1_DECAYTIME,
    CONN_DST_EG1_DELAYTIME,
    CONN_DST_EG1_HOLDTIME,
    CONN_DST_EG1_RELEASETIME,
    CONN_DST_EG1_SHUTDOWNTIME,
    CONN_DST_EG1_SUSTAINLEVEL,
    CONN_DST_EG2_ATTACKTIME,
    CONN_DST_EG2_DECAYTIME,
    CONN_DST_EG2_DELAYTIME,
    CONN_DST_EG2_HOLDTIME,
    CONN_DST_EG2_RELEASETIME,
    CONN_DST_EG2_SUSTAINLEVEL,
    CONN_DST_GAIN,
    CONN_DST_LFO_FREQUENCY,
    CONN_DST_LFO_STARTDELAY,
    CONN_DST_PAN,
    CONN_DST_PITCH,
    CONN_DST_VIB_FREQUENCY,
    CONN_DST_VIB_STARTDELAY,
    CONN_SRC_KEYNUMBER,
    CONN_SRC_KEYONVELOCITY,
    CONN_SRC_NONE,
    CONN_TRN_CONCAVE,
    SCALE_ONE,
    WAVELINK_CHANNEL_LEFT,
    WAVELINK_CHANNEL_RIGHT,
    WLOOP_TYPE_FORWARD,
    WLOOP_TYPE_RELEASE,
    ZERO_TIME,
    Connection,
)
from pysar_core.rendering import CHANNELS
from pysar_core.sequence.commands import FULL_VOLUME, MAX_KEY, PAN_CENTER, PAN_RANGE
from pysar_core.sounds import Bank, DecodedWaves, Instrument, Program
from pysar_core.sounds.banks import layered_program

PLAYED = {
    CONN_DST_GAIN,
    CONN_DST_PITCH,
    CONN_DST_PAN,
    CONN_DST_EG1_ATTACKTIME,
    CONN_DST_EG1_HOLDTIME,
    CONN_DST_EG1_DECAYTIME,
    CONN_DST_EG1_SUSTAINLEVEL,
    CONN_DST_EG1_RELEASETIME,
}
INERT = {
    CONN_DST_LFO_FREQUENCY,
    CONN_DST_LFO_STARTDELAY,
    CONN_DST_VIB_FREQUENCY,
    CONN_DST_VIB_STARTDELAY,
    CONN_DST_EG1_SHUTDOWNTIME,
    CONN_DST_EG2_ATTACKTIME,
    CONN_DST_EG2_DECAYTIME,
    CONN_DST_EG2_DELAYTIME,
    CONN_DST_EG2_HOLDTIME,
    CONN_DST_EG2_RELEASETIME,
    CONN_DST_EG2_SUSTAINLEVEL,
}

DEFAULT_VELOCITY = Connection(CONN_SRC_KEYONVELOCITY, CONN_SRC_NONE, CONN_DST_GAIN, CONN_TRN_CONCAVE, -960 * SCALE_ONE)
PLAYED_MODULATORS = (DEFAULT_VELOCITY, *VIBRATO)

KEY_PITCH = (CONN_SRC_KEYNUMBER, CONN_SRC_NONE, CONN_DST_PITCH)
NORMAL_KEY_PITCH = 12800 * SCALE_ONE

FULL_SUSTAIN_SCALE = FULL_SUSTAIN * SCALE_ONE
LOOPING_TYPES = {WLOOP_TYPE_FORWARD, WLOOP_TYPE_RELEASE}


def from_dls(data: Buffer) -> ImportedBank:
    """Convert DLS instruments into a game bank.

    Drum kits use bank 128. Unsupported playback features are returned as warnings.
    """
    collection = dls.read_dls(data)
    importer = _Importer(collection)
    programs: dict[int, Program | None] = {}
    for instrument in collection.instruments:
        bank = DRUM_BANK if instrument.drums else instrument.bank_msb
        program = bank * PROGRAMS_PER_BANK + instrument.program
        if program in programs:
            importer.warn(f"instrument {bank}:{instrument.program} occurs twice. Keeping the first")
            continue

        programs[program] = importer.program(instrument, f"{bank}:{instrument.program}")

    if importer.layered:
        layered = list(importer.layered)
        names = ", ".join(layered[:LISTED_PRESETS])
        more = len(layered) - LISTED_PRESETS
        if more > 0:
            names += f" and {more} more"

        importer.warn(f"only the first layer plays in instruments: {names}")

    by_number: list[Program | None] = [None] * (max(programs, default=-1) + 1)
    for number, found in programs.items():
        by_number[number] = found

    bank_model = Bank(by_number, DecodedWaves(importer.waves))
    return ImportedBank(bank_model, sorted(importer.warnings))


@dataclass(eq=False, slots=True)
class _Layer:
    """Combine a region with its inherited sample settings and articulation."""

    keys: range
    velocities: range
    region: dls.Region

    sample: dls.WaveSample

    values: dict[int, int]


class _Importer:
    """Build programs while sharing decoded waves and collecting warnings."""

    def __init__(self, collection: dls.Collection) -> None:
        self.collection = collection
        self.waves: list[Audio] = []
        self.warnings: set[str] = set()

        self.layered: dict[str, None] = {}

        self.wave_indices: dict[tuple[object, ...], int | None] = {}

        self.label = ""
        self.instruments: dict[tuple[_Layer, ...], Instrument | None] = {}

    def warn(self, message: str) -> None:
        self.warnings.add(message)

    def program(self, instrument: dls.Instrument, number: str) -> Program | None:
        self.label = f"{number} {instrument.name}".rstrip()
        self.instruments = {}
        layers = [self._layer(instrument, region) for region in instrument.regions]
        return layered_program(layers, self._instrument)

    def _layer(self, instrument: dls.Instrument, region: dls.Region) -> _Layer:
        """Resolve region settings before conversion.

        A region articulation replaces the instrument articulation. Its wsmp chunk replaces the wave's settings.
        """
        articulation = region.articulation
        if articulation is None:
            articulation = instrument.articulation or []

        values = {}
        for connection in articulation:
            unsourced = connection.source == connection.control == CONN_SRC_NONE
            if unsourced:
                values[connection.destination] = connection.scale

            self._check(connection, unsourced)

        sample = region.sample or self.collection.waves[region.wave].sample
        return _Layer(region.keys, region.velocities, region, sample or dls.WaveSample(), values)

    def _check(self, connection: Connection, unsourced: bool) -> None:
        if unsourced:
            played = connection.destination in PLAYED | INERT
            if not played and not _does_nothing(connection):
                self.warn(UNPLAYED_GENERATORS)

            return

        if connection.scale == 0:
            return

        routing = (connection.source, connection.control, connection.destination)
        if routing == KEY_PITCH:
            if connection.scale != NORMAL_KEY_PITCH:
                self.warn(UNPLAYED_SCALE_TUNING)
        elif connection not in PLAYED_MODULATORS:
            self.warn(UNPLAYED_MODULATORS)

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

    @staticmethod
    def _stereo_pair(layers: list[_Layer]) -> list[_Layer] | None:
        """Return the first two layers in left-to-right order if they share a stereo phase group."""
        if len(layers) < 2:
            return None

        first, second = layers[:2]
        if first.region.channel == WAVELINK_CHANNEL_RIGHT:
            first, second = second, first

        left = first.region.channel == WAVELINK_CHANNEL_LEFT
        right = second.region.channel == WAVELINK_CHANNEL_RIGHT
        phase_group = first.region.phase_group
        linked = phase_group != 0 and phase_group == second.region.phase_group
        return [first, second] if left and right and linked else None

    def _build_instrument(self, layers: list[_Layer]) -> Instrument | None:
        wave = self._wave(layers)
        if wave is None:
            return None

        values, sample = layers[0].values, layers[0].sample
        root = sample.unity_note if 0 <= sample.unity_note <= MAX_KEY else DEFAULT_ROOT_KEY
        cents = sample.fine_tune + values.get(CONN_DST_PITCH, 0) / SCALE_ONE

        gain = min(sample.attenuation + values.get(CONN_DST_GAIN, 0), 0) / SCALE_ONE
        volume = round(FULL_VOLUME * 10 ** (gain / CENTIBELS_PER_DECADE))

        pan = sum(layer.values.get(CONN_DST_PAN, 0) for layer in layers) / SCALE_ONE
        pan_value = round(PAN_CENTER + pan / PAN_SIDE * PAN_RANGE)

        def time(destination: int) -> float:
            return scale_timecents(values.get(destination, ZERO_TIME))

        sustain = values.get(CONN_DST_EG1_SUSTAINLEVEL, FULL_SUSTAIN_SCALE) / SCALE_ONE
        return Instrument(
            wave=wave,
            attack=_closest(ATTACKS, time(CONN_DST_EG1_ATTACKTIME)),
            hold=_closest(HOLDS, time(CONN_DST_EG1_HOLDTIME)),
            decay=_closest(FALLS, time(CONN_DST_EG1_DECAYTIME)),
            sustain=_closest(SUSTAINS, sustain),
            release=_closest(FALLS, time(CONN_DST_EG1_RELEASETIME)),
            alternate_assign=min(layers[0].region.key_group, MAX_ALTERNATE_ASSIGN),
            original_key=root,
            volume=volume,
            pan=min(max(pan_value, 0), PAN_CENTER + PAN_RANGE),
            tune=2 ** (cents / CENTS_PER_OCTAVE),
        )

    def _wave(self, layers: list[_Layer]) -> int | None:
        sample = layers[0].sample
        key = (sample.loop, sample.loop_type, *(layer.region.wave for layer in layers))
        if key not in self.wave_indices:
            self.wave_indices[key] = self._add_wave(layers)

        return self.wave_indices[key]

    def _add_wave(self, layers: list[_Layer]) -> int | None:
        """Decode the selected layers and return their wave index.

        A stereo pair takes one channel from each wave. A single layer keeps at most two channels.
        Loop settings come from the first layer.
        """
        waves = [self.collection.waves[layer.region.wave] for layer in layers]
        channels: list[SampleArray] = []
        for wave in waves:
            if not wave.channels[0] or wave.sample_rate <= 0:
                self.warn(f"wave {wave.name!r} has no samples or a nonpositive sample rate {wave.sample_rate}")
                return None

            channels += wave.channels[: CHANNELS if len(waves) == 1 else 1]

        name = waves[0].name
        loop = self._loop(name, layers[0].sample, len(channels[0]))

        length = min(len(channel) for channel in channels)
        if loop is not None:
            length = min(length, loop[1])
            if loop[1] > length:
                loop = None

        audio = Audio([channel[:length] for channel in channels], waves[0].sample_rate, loop)
        self.waves.append(audio)
        return len(self.waves) - 1

    def _loop(self, name: str, sample: dls.WaveSample, length: int) -> tuple[int, int] | None:
        if sample.loop is None:
            return None

        if sample.loop_type not in LOOPING_TYPES:
            self.warn(f"wave {name!r} uses unsupported loop type {sample.loop_type}. Playing once")
            return None

        start, loop_length = sample.loop
        if not 0 <= start < start + loop_length <= length:
            self.warn(f"wave {name!r} has a broken loop {start}..{start + loop_length}. Playing once")
            return None

        return start, start + loop_length


def _does_nothing(connection: Connection) -> bool:
    """Recognize an unsourced connection with no audible effect."""
    if connection.destination == CONN_DST_EG1_DELAYTIME:
        return scale_timecents(connection.scale) <= MIN_TIMECENTS

    return connection.scale == 0


def _closest(table: list[float], value: float) -> int:
    return min(ENVELOPE_VALUES, key=lambda index: abs(table[index] - value))
