"""Store edited programs in JAudio instrument banks of either IBNK layout.

stored_program() turns a program of shared regions into IBNK records. Parts that still read as they did keep their
records, so their exact values stay. That covers table envelopes, oscillators, effects and the floats behind rounded
volumes. Changed parts get new records. Nothing here changes a record in place because other programs, drum keys or
instruments may share it. An edit that ends up storing what the bank holds returns the replaced record.
new_envelope_tables() lists the version 1 envelope tables an edit needs. The model adds them to the bank first.

A JAudio instrument plays one envelope on all its regions, and a drum key one pan and release on all its velocities.
Programs that need more are refused, as are settings the banks don't store.
"""

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, fields, replace
from typing import Any, TypeVar

from pysar_core.binary.structs import size_of
from pysar_core.errors import WriteError
from pysar_core.formats.jaudio import ibnk, ibnk0
from pysar_core.sequence.commands import FULL_VOLUME, PAN_CENTER
from pysar_core.sounds import envelope, jaudio2_banks
from pysar_core.sounds.banks import (
    ALL_VALUES,
    INTERPOLATION_POLYPHASE,
    Bank,
    Instrument,
    KeyRegion,
    Program,
    ProgramKind,
    VelocityRegion,
)
from pysar_core.sounds.jaudio2_banks import DRUM_OSCILLATOR, WaveSystemWaves, envelope_of, region_spans
from pysar_core.sounds.jaudio2_writing import (
    FULL_LEVEL,
    LINEAR,
    LONGEST_PART,
    SEMITONE,
    adsr_oscillator,
    drum_release_ticks,
    nearest_reading,
    release_table,
)
from pysar_core.sounds.oscillators import (
    DIRECT_RELEASE_TICKS,
    FIRST_END_MODE,
    LEVEL_ONE,
    MODE_HOLD,
    TARGET_VOLUME,
    TICKS_PER_SECOND,
    Effect,
    Oscillator,
    Oscillators,
    RandomEffect,
    SenseEffect,
    Table,
    close_envelope,
    course_of,
)
from pysar_core.sounds.programs import stored_at

AnyBank = ibnk.Ibnk | ibnk0.Ibnk0
Record = ibnk.Program | ibnk0.Program
AnyInstrument = ibnk.Instrument | ibnk0.Instrument
AnyDrumSet = ibnk.DrumSet | ibnk0.DrumSet
AnyKeyRegion = ibnk.KeyRegion | ibnk0.KeyRegion
AnyDrumKey = ibnk.PercussionKey | ibnk0.PercussionKey
AnyOscillator = ibnk.Oscillator | ibnk0.Oscillator
# A wave number's wave system ID and wave ID, or None if the bank has no such wave
Address = Callable[[int], tuple[int, int] | None]
Envelope = tuple[int, int, int, int, int]
Shape = tuple[tuple[Oscillator, ...], tuple[Effect, ...]]
R = TypeVar("R")

POINT_SIZE = size_of(ibnk.EnvelopePoint)
# The table the bank writer gives an oscillator without one
DEFAULT_TABLE: Table = ((LINEAR, 0, FULL_LEVEL), (MODE_HOLD, 0, 0))
MILLISECONDS = 1000
DRUM_PAN_TOP = 127
OSCILLATOR_SLOTS = 2
RELEASE_CURVE_BITS = 0xFFFF & ~DIRECT_RELEASE_TICKS

ONE_ENVELOPE = "JAudio instruments play one envelope on all their regions"
ONE_DRUM_PAN = "JAudio drum keys play one pan on all their regions"
ONE_DRUM_RELEASE = "JAudio drum keys play one release on all their regions"
ONE_DRUM_EFFECTS = "JAudio drum keys play one set of effects on all their regions"
DRUM_ENVELOPE = "JAudio drum keys keep only the release of an envelope"
DRUM_SENSES = "drum keys of this bank keep only random effects"
MELODIC_PAN = "JAudio banks store a pan only for drum keys"
NO_DRUM_PANS = "this drum set stores no pans or releases"
UNSTORED = (
    ("ignores_note_off", False, "regions that play to the end"),
    ("alternate_assign", 0, "alternate assign groups"),
    ("interpolation", INTERPOLATION_POLYPHASE, "interpolation settings"),
    ("surround_pan", 0, "surround pans"),
)


@dataclass(slots=True)
class EnvelopeTables:
    """Find the offsets of version 1 envelope tables by their points.

    Args:
        adding: Place missing tables after the bank's points instead of refusing them. new lists them.
    """

    bank: ibnk.Ibnk
    adding: bool = False
    new: list[Table] = field(default_factory=list)
    _offsets: dict[Table, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        points = self.bank.envelope_points
        start = 0
        for index, point in enumerate(points):
            if point.mode >= FIRST_END_MODE:
                self._offsets.setdefault(_table(points[start : index + 1]), start * POINT_SIZE)
                start = index + 1

        for oscillator in self.bank.oscillators:
            for offset in (oscillator.attack_envelope, oscillator.release_envelope):
                try:
                    self._offsets.setdefault(_table(self.bank.envelope(offset)), offset)
                except ValueError:
                    continue

    def offset(self, table: Table | None) -> int:
        table = table or DEFAULT_TABLE
        found = self._offsets.get(table)
        if found is not None:
            return found

        if not self.adding:
            raise WriteError(f"the bank has no envelope table {table!r}")

        offset = (len(self.bank.envelope_points) + sum(len(each) for each in self.new)) * POINT_SIZE
        self._offsets[table] = offset
        self.new.append(table)
        return offset


@dataclass(slots=True)
class Storing:
    """What storing programs needs to know about a bank.

    Args:
        played: The bank's programs as they read now.
        address: Finds where a wave number of waves is stored.
        gap: The wave system ID and wave ID of a region that fills a velocity gap and plays nothing.
        tables: Version 1 envelope tables. None for version 0 banks.
    """

    bank: AnyBank
    played: Bank
    waves: WaveSystemWaves
    address: Address
    gap: tuple[int, int]
    tables: EnvelopeTables | None = None


def stored_program(
    storing: Storing, program: Program | None, kind: ProgramKind | None, replaced: Record | None
) -> Record | None:
    """Return the record that stores a program, reusing every record that still reads the same.

    Args:
        kind: DRUM_SET stores a drum set and anything else an instrument.

    Raises:
        WriteError: If the bank can't store the program.
    """
    if not program:
        return None

    return _Builder(storing).program(program, kind, replaced)


def new_envelope_tables(
    storing: Storing, program: Program | None, kind: ProgramKind | None, replaced: Record | None
) -> list[Table]:
    """Return the tables stored_program() needs added to a version 1 bank, in the order to append them.

    Raises like stored_program().
    """
    bank = storing.bank
    if not isinstance(bank, ibnk.Ibnk):
        return []

    tables = EnvelopeTables(bank, adding=True)
    stored_program(replace(storing, tables=tables), program, kind, replaced)
    return tables.new


@dataclass(frozen=True, slots=True)
class Stores:
    """What a JAudio program keeps of its regions' settings.

    An instrument keeps one envelope, its oscillators and effects for all its regions. A drum key keeps a pan, a
    release and effects for all its velocities. Velocity regions keep their wave, volume and tune.

    Args:
        pans: Whether drum keys keep a pan and a release. Version 0 drum sets without them play the middle.
        oscillators: Most oscillators an instrument plays. 0 for drum sets.
        random_effects: Most random effects. None for no limit.
        sense_effects: Most key or velocity sense effects. None for no limit.
        optional_tables: Whether oscillators may go without an attack or release table. Version 1 banks name one.
    """

    drums: bool
    pans: bool
    oscillators: int
    random_effects: int | None
    sense_effects: int | None
    optional_tables: bool


def program_stores(bank: AnyBank, number: int, kind: ProgramKind | None) -> Stores:
    """Return what a program number of a bank keeps, for the kind it holds or is to hold."""
    version_0 = isinstance(bank, ibnk0.Ibnk0)
    if isinstance(bank, ibnk0.Ibnk0):
        kind = number_kind(bank, number) or kind

    if kind is not ProgramKind.DRUM_SET:
        effects = ibnk0.SLOTS if version_0 else None
        return Stores(False, False, OSCILLATOR_SLOTS, effects, effects, version_0)

    program = bank.programs[number] if 0 <= number < len(bank.programs) else None
    pans = not isinstance(program, ibnk0.DrumSet) or program.pans is not None
    return Stores(True, pans, 0, ibnk0.SLOTS if version_0 else None, 0 if version_0 else None, version_0)


def number_kind(bank: ibnk0.Ibnk0, number: int) -> ProgramKind | None:
    """Return the kind a version 0 bank keeps at a program number, None for numbers without one.

    Drum set and instrument numbers have their kind even while they play nothing.
    """
    if number in ibnk0.DRUM_SET_PROGRAMS:
        return ProgramKind.DRUM_SET

    program = bank.programs[number] if 0 <= number < len(bank.programs) else None
    if isinstance(program, ibnk0.Instrument):
        return jaudio2_banks.instrument_kind(program)

    return ProgramKind.SINGLE if number in ibnk0.INSTRUMENT_PROGRAMS else None


@dataclass(frozen=True, slots=True)
class _Stored:
    """A stored velocity region and how it reads. played is None if it plays nothing."""

    keys: range
    velocities: range
    record: ibnk.VelocityRegion
    played: Instrument | None


class _Builder:
    def __init__(self, storing: Storing) -> None:
        self.storing = storing
        self.bank = storing.bank
        self.version_0 = isinstance(storing.bank, ibnk0.Ibnk0)
        pairs = zip(self.bank.programs, storing.played.programs, strict=False)
        self._read: dict[int, Program | None] = {id(record): played for record, played in pairs}

    def program(self, program: Program, kind: ProgramKind | None, replaced: Record | None) -> Record:
        same = self.same_program(program, kind, replaced)
        if same is not None:
            return same

        if kind is ProgramKind.DRUM_SET:
            return self.drum_set(program, replaced if isinstance(replaced, ibnk.DrumSet | ibnk0.DrumSet) else None)

        return self.instrument(program, replaced if isinstance(replaced, ibnk.Instrument | ibnk0.Instrument) else None)

    def same_program(self, program: Program, kind: ProgramKind | None, replaced: Record | None) -> Record | None:
        """Return a record of the bank that already reads as the program, like the one a copy came from."""
        any_kind = replaced is None and not self.version_0
        records: list[Record | None] = [replaced, *self.bank.programs]
        for record in records:
            if record is None or self._read.get(id(record)) != program:
                continue

            if any_kind or isinstance(record, ibnk.DrumSet | ibnk0.DrumSet) == (kind is ProgramKind.DRUM_SET):
                return record

        return None

    def instrument(self, program: Program, base: AnyInstrument | None) -> AnyInstrument:
        for region in _regions(program):
            _check_unstored(region.instrument, drum=False)

        played = self._read.get(id(base)) if base is not None else None
        stored = [] if base is None else _stored_regions(base, played)
        volume, pitch = (base.volume, base.pitch) if base is not None else (1.0, 1.0)
        key_regions: list[Any] = self.key_regions(program, base, played, stored, volume, pitch)
        shape = self.shape(program, played)
        oscillators: list[Any] = [] if shape is None else [self.oscillator(each) for each in shape[0]]
        effects: list[Any] = [] if shape is None else [self.effect(each) for each in shape[1]]
        made: AnyInstrument
        if isinstance(base, ibnk0.Instrument) or (base is None and self.version_0):
            if shape is None:
                assert base is not None
                oscillators, rands, senses = base.oscillators, base.rands, base.senses
            else:
                oscillators = _slots(oscillators, "oscillators")
                rands = _slots([each for each in effects if isinstance(each, ibnk0.Rand)], "random effects")
                senses = _slots([each for each in effects if isinstance(each, ibnk0.Sense)], "sense effects")

            flag = 0 if base is None else base.flag
            made = ibnk0.Instrument(flag, volume, pitch, oscillators, rands, senses, key_regions)
        else:
            if shape is None:
                assert base is not None
                oscillators, effects = list(base.oscillators), list(base.effects)

            made = ibnk.Instrument(oscillators, effects, key_regions, volume, pitch)

        return base if base is not None and _same(made, base) else made

    def key_regions(
        self,
        program: Program,
        base: AnyInstrument | None,
        played: Program | None,
        stored: list[_Stored],
        volume: float,
        pitch: float,
    ) -> list[AnyKeyRegion]:
        """Return the key region records of an instrument.

        Key regions that read as wanted keep their records. So do key regions that play nothing in a gap of the
        same keys. Other gaps get an empty key region.
        """
        records: dict[range, Any] = {}
        if base is not None:
            records = dict(region_spans((each.key, each) for each in base.key_regions))

        readings = {each.keys: each for each in played or ()}
        made: list[AnyKeyRegion] = []
        low = ALL_VALUES.start
        for key_region in program:
            if key_region.keys.start > low:
                made.append(self.key_gap(range(low, key_region.keys.start), records, readings))

            old = records.get(key_region.keys)
            reading = readings.get(key_region.keys)
            if old is not None and reading is not None and _alike(reading.velocities, key_region.velocities):
                made.append(old)
            else:
                velocities = self.velocities(key_region.keys, key_region.velocities, old, stored, volume, pitch, None)
                made.append(self.key_region(key_region.keys.stop - 1, velocities))

            low = key_region.keys.stop

        rest = range(low, ALL_VALUES.stop)
        if rest and rest in records and rest not in readings:
            made.append(records[rest])

        return made

    def key_gap(self, keys: range, records: dict[range, Any], readings: dict[range, KeyRegion]) -> AnyKeyRegion:
        old: AnyKeyRegion | None = records.get(keys)
        if old is not None and keys not in readings:
            return old

        return self.key_region(keys.stop - 1, [])

    def key_region(self, top: int, velocities: list[ibnk.VelocityRegion]) -> AnyKeyRegion:
        if self.version_0:
            return ibnk0.KeyRegion(top, velocities)

        return ibnk.KeyRegion(top, velocities)

    def velocities(
        self,
        keys: range,
        regions: Sequence[VelocityRegion],
        old: AnyKeyRegion | AnyDrumKey | None,
        stored: list[_Stored],
        volume: float,
        pitch: float,
        drum_key: int | None,
    ) -> list[ibnk.VelocityRegion]:
        """Return the velocity records of a key region or drum key.

        A gap keeps the record of old that plays nothing there. Other gaps get a record that plays no wave.

        Args:
            volume: The instrument's or drum key's own volume factor.
            pitch: The instrument's or drum key's own pitch factor.
            drum_key: The key a drum key plays at, None for an instrument.
        """
        unplayed: dict[range, ibnk.VelocityRegion] = {}
        if old is not None:
            playing = {id(each.record) for each in stored if each.played is not None}
            spans = region_spans((each.velocity, each) for each in old.velocities)
            unplayed = {span: record for span, record in spans if id(record) not in playing}

        made = []
        low = ALL_VALUES.start
        for region in regions:
            if region.velocities.start > low:
                made.append(self.velocity_gap(range(low, region.velocities.start), unplayed))

            made.append(self.velocity(keys, region, stored, volume, pitch, drum_key))
            low = region.velocities.stop

        rest = unplayed.get(range(low, ALL_VALUES.stop))
        if rest is not None:
            made.append(rest)

        return made

    def velocity_gap(self, velocities: range, unplayed: dict[range, ibnk.VelocityRegion]) -> ibnk.VelocityRegion:
        found = unplayed.get(velocities)
        if found is not None:
            return found

        system, wave = self.storing.gap
        return ibnk.VelocityRegion(velocities.stop - 1, wsys_id=system, wave_id=wave)

    def velocity(
        self, keys: range, region: VelocityRegion, stored: list[_Stored], volume: float, pitch: float, key: int | None
    ) -> ibnk.VelocityRegion:
        wanted = region.instrument
        top = region.velocities.stop - 1
        played = [((each.keys, each.velocities), each) for each in stored if each.played is not None]
        source = stored_at(played, keys, region.velocities)
        reading = None if source is None else source.played
        if source is not None and reading is not None and _values(reading) == _values(wanted):
            return source.record if source.record.velocity == top else replace(source.record, velocity=top)

        if source is not None and reading is not None and reading.wave == wanted.wave:
            system, wave = source.record.wsys_id, source.record.wave_id
        else:
            system, wave = self.address(wanted.wave)

        if source is not None and reading is not None and reading.volume == wanted.volume:
            stored_volume = source.record.volume
        else:
            stored_volume = _divided(_volume(wanted), volume, "volume")

        pitched = (wanted.wave, wanted.original_key, wanted.tune)
        if source is not None and reading is not None and (reading.wave, reading.original_key, reading.tune) == pitched:
            stored_pitch = source.record.pitch
        else:
            base_key = key if key is not None else self.storing.waves.record(wanted.wave).base_key
            shifted = wanted.tune * SEMITONE ** (base_key - wanted.original_key)
            stored_pitch = _divided(shifted, pitch, "pitch")

        return ibnk.VelocityRegion(top, wsys_id=system, wave_id=wave, volume=stored_volume, pitch=stored_pitch)

    def address(self, wave: int) -> tuple[int, int]:
        found = self.storing.address(wave)
        if found is None:
            raise WriteError(f"the bank's wave system has no wave {wave!r}")

        return found

    def shape(self, program: Program, played: Program | None) -> Shape | None:
        """Return the oscillators and effects the instrument's regions need, None if the current ones do."""
        current = next((region.instrument.oscillators for region in _regions(played or ())), None)
        wanted = {wanted_shape(region.instrument, current) for region in _regions(program)}
        if len(wanted) > 1:
            raise WriteError(ONE_ENVELOPE)

        (shape,) = wanted
        if shape is not None and len(shape[0]) > OSCILLATOR_SLOTS:
            raise WriteError(f"JAudio instruments play at most {OSCILLATOR_SLOTS} oscillators, got {len(shape[0])!r}")

        return shape

    def oscillator(self, wanted: Oscillator) -> AnyOscillator:
        for record in self.bank.oscillators:
            if self.read_oscillator(record) == wanted:
                return record

        if isinstance(self.bank, ibnk0.Ibnk0):
            attack = self.envelope(wanted.attack, None)
            release = attack if wanted.release_continues else self.envelope(wanted.release, attack)
            return ibnk0.Oscillator(wanted.target, wanted.rate, attack, release, wanted.scale, wanted.vertex)

        tables = self.storing.tables
        assert tables is not None
        attack_offset = tables.offset(wanted.attack)
        release_offset = attack_offset if wanted.release_continues else tables.offset(wanted.release)
        return ibnk.Oscillator(
            target=wanted.target,
            rate=wanted.rate,
            attack_envelope=attack_offset,
            release_envelope=release_offset,
            scale=wanted.scale,
            vertex=wanted.vertex,
        )

    def read_oscillator(self, record: AnyOscillator) -> Oscillator | None:
        """Return the oscillator a record reads as, None if its tables are gone."""
        if isinstance(record, ibnk0.Oscillator):
            attack, release = record.attack, record.release
            return Oscillator(
                record.target,
                record.rate,
                None if attack is None else _table(attack.points),
                None if release is None else _table(release.points),
                record.width,
                record.vertex,
                release_continues=attack is not None and attack is release,
            )

        bank = self.bank
        assert isinstance(bank, ibnk.Ibnk)
        try:
            tables = _table(bank.envelope(record.attack_envelope)), _table(bank.envelope(record.release_envelope))
        except ValueError:
            return None

        continues = record.attack_envelope == record.release_envelope
        return Oscillator(record.target, record.rate, *tables, record.scale, record.vertex, release_continues=continues)

    def envelope(self, table: Table | None, other_than: ibnk0.Envelope | None) -> ibnk0.Envelope | None:
        if table is None:
            return None

        assert isinstance(self.bank, ibnk0.Ibnk0)
        for record in self.bank.envelopes:
            if record is not other_than and _table(record.points) == table:
                return record

        return ibnk0.Envelope([ibnk.EnvelopePoint(mode=mode, time=time, value=value) for mode, time, value in table])

    def effect(self, wanted: Effect) -> Any:
        if isinstance(wanted, RandomEffect):
            for rand in self.bank.rands:
                if _read_effect(rand) == wanted:
                    return rand

            made = ibnk0.Rand() if self.version_0 else ibnk.Rand()
            made.target, made.base, made.range = wanted.target, wanted.base, wanted.range
            return made

        for sense in self.bank.senses:
            if _read_effect(sense) == wanted:
                return sense

        sensing = ibnk0.Sense() if self.version_0 else ibnk.Sense()
        sensing.target, sensing.sense_type, sensing.max_point = wanted.target, wanted.sense, wanted.max_point
        sensing.start_level, sensing.end_level = wanted.start_level, wanted.end_level
        return sensing

    def drum_set(self, program: Program, base: AnyDrumSet | None) -> AnyDrumSet:
        played = {each.keys.start: each for each in self._read.get(id(base)) or ()} if base is not None else {}
        wanted: dict[int, KeyRegion] = {}
        for key_region in program:
            for region in key_region.velocities:
                _check_unstored(region.instrument, drum=True)

            wanted.update(dict.fromkeys(key_region.keys, key_region))

        old_keys: list[Any] = list(base.keys) if base is not None else []
        count = ibnk0.DRUM_KEYS if self.version_0 else max(len(old_keys), max(wanted) + 1)
        drums = _Drums(base, self.version_0)
        keys: list[Any] = []
        for key in range(count):
            old = old_keys[key] if key < len(old_keys) else None
            if key in wanted:
                # A key new to the drum set starts from the drum key at its region's lowest key
                source_key = key if old is not None else wanted[key].keys.start
                source = old_keys[source_key] if source_key < len(old_keys) else None
                keys.append(self.drum_key(key, wanted[key], source_key, source, played.get(source_key), drums))
            elif old is not None and key not in played:
                keys.append(old)
            else:
                keys.append(None)

        made: AnyDrumSet
        if self.version_0:
            made = ibnk0.DrumSet(keys, drums.pans, drums.releases)
        else:
            made = ibnk.DrumSet(keys)

        return base if base is not None and _same(made, base) else made

    def drum_key(
        self, key: int, wanted: KeyRegion, source_key: int, source: Any, reading: KeyRegion | None, drums: "_Drums"
    ) -> AnyDrumKey:
        instruments = [region.instrument for region in wanted.velocities]
        pan = _one({each.pan for each in instruments}, ONE_DRUM_PAN)
        release = _one({each.release for each in instruments}, ONE_DRUM_RELEASE)
        if any(_envelope(each)[:-1] != DRUM_READING[:-1] for each in instruments):
            raise WriteError(DRUM_ENVELOPE)

        was = reading.velocities[0].instrument if reading is not None else None
        stored_pan = drums.pan(source_key, source, was, pan)
        given = {each.oscillators.direct_release for each in instruments if each.oscillators is not None}
        direct = next(iter(given)) if len(given) == 1 else None
        stored_release = drums.release(source_key, source, was, release, direct)
        stored = [] if source is None else _drum_regions(source, reading)
        volume, pitch = (source.volume, source.pitch) if source is not None else (1.0, 1.0)
        velocities = self.velocities(range(key, key + 1), wanted.velocities, source, stored, volume, pitch, key)
        effects = self.drum_effects(instruments, source, was)
        made: AnyDrumKey
        if self.version_0:
            made = ibnk0.PercussionKey(volume, pitch, effects, velocities)
            drums.set(key, stored_pan, stored_release)
        else:
            made = ibnk.PercussionKey(volume, pitch, stored_pan, stored_release, effects, velocities)

        return source if source is not None and _same(made, source) else made

    def drum_effects(self, instruments: list[Instrument], source: Any, was: Instrument | None) -> list[Any]:
        """Return the effect records of a drum key: rands slots for version 0 banks."""
        if source is None:
            kept: list[Any] = [None] * ibnk0.SLOTS if self.version_0 else []
        else:
            kept = list(source.rands) if self.version_0 else list(source.effects)

        given = {each.oscillators.effects for each in instruments if each.oscillators is not None}
        current = was.oscillators.effects if was is not None and was.oscillators is not None else None
        if not given or given == {current}:
            return kept

        effects = _one(given, ONE_DRUM_EFFECTS)
        if not self.version_0:
            return [self.effect(each) for each in effects]

        if any(isinstance(each, SenseEffect) for each in effects):
            raise WriteError(DRUM_SENSES)

        return _slots([self.effect(each) for each in effects], "random effects")


DRUM_READING = envelope_of(Oscillators((DRUM_OSCILLATOR,)))


def wanted_shape(wanted: Instrument, current: Oscillators | None) -> Shape | None:
    """Return the oscillators and effects that store an instrument's envelope, None if current ones do.

    Oscillators the instrument names are kept if they read as its envelope. Otherwise its envelope replaces the
    volume oscillator of the instrument's or the current oscillators. A release edit keeps the attack table.
    """
    asked = _envelope(wanted)
    given = wanted.oscillators
    kept = given is None or (current is not None and _shape(given) == _shape(current))
    if current is not None and asked == envelope_of(current) and kept:
        return None

    if given is not None and asked == envelope_of(given):
        return given.slots, given.effects

    template = given or current
    slots = template.slots if template is not None else ()
    effects = template.effects if template is not None else ()
    first = slots[0] if slots else None
    if template is None or first is None or first.target != TARGET_VOLUME:
        return (adsr_oscillator(_without_shape(wanted)), *slots), effects

    if asked[:-1] == envelope_of(template)[:-1]:
        return (_with_release(first, asked[-1]), *slots[1:]), effects

    return (adsr_oscillator(_without_shape(wanted)), *slots[1:]), effects


def stored_envelope(current: Instrument, wanted: Envelope, *, drum: bool) -> Envelope:
    """Return the attack, hold, decay, sustain and release a region reads as once it stores an envelope.

    Args:
        current: The region as it reads now. Its oscillators name the table a release edit keeps.
        wanted: Envelope settings, each 0-127.
        drum: Whether the region belongs to a drum key. Those keep only a release.
    """
    if drum:
        if wanted[-1] == current.release:
            return (*DRUM_READING[:-1], current.release)

        ticks = drum_release_ticks(wanted[-1])
        return (*DRUM_READING[:-1], close_envelope(DRUM_OSCILLATOR, ticks).release)

    attack, hold, decay, sustain, release = wanted
    asked = replace(current, attack=attack, hold=hold, decay=decay, sustain=sustain, release=release)
    shape = wanted_shape(asked, current.oscillators)
    if shape is None:
        return _envelope(current)

    return envelope_of(Oscillators(shape[0]))


class _Drums:
    """Find the pans and releases drum keys store. Version 0 drum sets keep them per key in the set."""

    def __init__(self, base: AnyDrumSet | None, version_0: bool) -> None:
        self.version_0 = version_0
        new = ibnk0.DrumSet()
        self.pans: tuple[int, ...] | None = new.pans
        self.releases: tuple[int, ...] | None = new.releases
        if isinstance(base, ibnk0.DrumSet):
            self.pans, self.releases = base.pans, base.releases

        self._stored_pans, self._stored_releases = self.pans, self.releases

    def pan(self, key: int, source: Any, was: Instrument | None, pan: int) -> int:
        """Return the stored pan of a drum key.

        Args:
            key: The key whose drum key source is.
            was: How source reads, None if it plays nothing.
        """
        if was is not None and was.pan == pan:
            return self._stored(source, key, "pan")

        if not 0 <= pan <= DRUM_PAN_TOP:
            raise WriteError(f"drum pans must be 0-{DRUM_PAN_TOP}, got {pan!r}")

        if self.version_0 and self.pans is None:
            raise WriteError(NO_DRUM_PANS)

        return pan

    def release(self, key: int, source: Any, was: Instrument | None, release: int, direct: int | None) -> int:
        """Return the stored direct release of a drum key. Arguments are like pan()'s.

        Args:
            direct: The direct release the drum key had where it was copied from. It's kept if it reads as release.
        """
        if was is not None and was.release == release:
            return self._stored(source, key, "release")

        if self.version_0 and self.releases is None:
            raise WriteError(NO_DRUM_PANS)

        if direct and close_envelope(DRUM_OSCILLATOR, direct).release == release:
            return direct

        curve = self._stored(source, key, "release") & RELEASE_CURVE_BITS if source is not None else 0
        return curve | drum_release_ticks(release)

    def _stored(self, source: Any, key: int, name: str) -> int:
        if not self.version_0:
            stored: int = getattr(source, name)
            return stored

        # Drum sets without pans keep none, and set() drops this value
        values = self._stored_pans if name == "pan" else self._stored_releases
        return 0 if values is None else values[key]

    def set(self, key: int, pan: int, release: int) -> None:
        if self.pans is None or self.releases is None:
            return

        self.pans = (*self.pans[:key], pan, *self.pans[key + 1 :])
        self.releases = (*self.releases[:key], release, *self.releases[key + 1 :])


def _with_release(oscillator: Oscillator, release: int) -> Oscillator:
    """Return the oscillator with a release table that reads back as release, or as near as its rate allows."""
    sustain = envelope.sustain_level(close_envelope(oscillator).sustain)
    milliseconds = envelope.fall_milliseconds(sustain, envelope.SILENCE, release)
    estimate = round(min(milliseconds * TICKS_PER_SECOND * oscillator.rate / MILLISECONDS, LONGEST_PART))
    level = max(0, min(FULL_LEVEL, round(LEVEL_ONE * course_of(oscillator.attack).level)))

    def made(ticks: int) -> Oscillator:
        return replace(oscillator, release=release_table(ticks, level), release_continues=False)

    def read(ticks: int) -> int:
        return close_envelope(made(ticks)).release

    return made(nearest_reading(read, release, estimate, LONGEST_PART))


def _without_shape(instrument: Instrument) -> Instrument:
    return replace(instrument, oscillators=None)


def _envelope(instrument: Instrument) -> Envelope:
    return instrument.attack, instrument.hold, instrument.decay, instrument.sustain, instrument.release


def _shape(oscillators: Oscillators) -> Shape:
    return oscillators.slots, oscillators.effects


def _values(instrument: Instrument) -> Instrument:
    """Return what a velocity record stores of an instrument, as an instrument."""
    return replace(instrument, attack=0, hold=0, decay=0, sustain=0, release=0, pan=PAN_CENTER, oscillators=None)


def _alike(played: Sequence[VelocityRegion], wanted: Sequence[VelocityRegion]) -> bool:
    if len(played) != len(wanted):
        return False

    return all(
        first.velocities == second.velocities and _values(first.instrument) == _values(second.instrument)
        for first, second in zip(played, wanted, strict=True)
    )


def _volume(instrument: Instrument) -> float:
    shape = instrument.oscillators
    if shape is not None and round(shape.volume * FULL_VOLUME) == instrument.volume:
        return shape.volume

    return instrument.volume / FULL_VOLUME


def _divided(value: float, by: float, what: str) -> float:
    if by == 0:
        raise WriteError(f"cannot change a region's {what} while its instrument's {what} is 0")

    return value / by


def _check_unstored(instrument: Instrument, *, drum: bool) -> None:
    if not drum and instrument.pan != PAN_CENTER:
        raise WriteError(MELODIC_PAN)

    for name, default, what in UNSTORED:
        if getattr(instrument, name) != default:
            raise WriteError(f"JAudio banks store no {what}")


def _one(values: set[R], message: str) -> R:
    if len(values) != 1:
        raise WriteError(message)

    (value,) = values
    return value


def _regions(program: Program) -> Iterable[VelocityRegion]:
    return (region for key_region in program for region in key_region.velocities)


def _find(program: Program | None, key: int, velocity: int) -> Instrument | None:
    for key_region in program or ():
        if key in key_region.keys:
            return next((each.instrument for each in key_region.velocities if velocity in each.velocities), None)

    return None


def _stored_regions(instrument: AnyInstrument, played: Program | None) -> list[_Stored]:
    stored = []
    for keys, key_region in region_spans((each.key, each) for each in instrument.key_regions):
        for velocities, record in region_spans((each.velocity, each) for each in key_region.velocities):
            stored.append(_Stored(keys, velocities, record, _find(played, keys.start, velocities.start)))

    return stored


def _drum_regions(key: AnyDrumKey, reading: KeyRegion | None) -> list[_Stored]:
    """Pair a drum key's velocity records with how they read. They match regions of any key."""
    played = None if reading is None else (KeyRegion(ALL_VALUES, reading.velocities),)
    return [
        _Stored(ALL_VALUES, velocities, record, _find(played, 0, velocities.start))
        for velocities, record in region_spans((each.velocity, each) for each in key.velocities)
    ]


def _table(points: Iterable[ibnk.EnvelopePoint]) -> Table:
    return tuple((point.mode, point.time, point.value) for point in points)


def _read_effect(record: Any) -> Effect:
    if isinstance(record, ibnk.Rand | ibnk0.Rand):
        return RandomEffect(record.target, record.base, record.range)

    return SenseEffect(record.target, record.sense_type, record.max_point, record.start_level, record.end_level)


def _slots(records: list[Any], what: str) -> list[Any]:
    """Return version 0 slots holding records, which may already include empty slots."""
    if len(records) == ibnk0.SLOTS:
        return records

    present = [each for each in records if each is not None]
    if len(present) > ibnk0.SLOTS:
        raise WriteError(f"instruments of this bank hold {ibnk0.SLOTS} {what}, got {len(present)!r}")

    return present + [None] * (ibnk0.SLOTS - len(present))


def _same(made: Any, old: Any) -> bool:
    """Tell whether a new record stores what old does."""
    if type(made) is not type(old):
        return False

    for each in fields(made):
        first, second = getattr(made, each.name), getattr(old, each.name)
        if isinstance(first, list | tuple) and isinstance(second, list | tuple):
            if len(first) != len(second) or any(a is not b and a != b for a, b in zip(first, second, strict=True)):
                return False
        elif first is not second and first != second:
            return False

    return True
