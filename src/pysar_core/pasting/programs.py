"""Add bank programs with their waves to a bank of any platform.

copy_programs() takes programs of an archive's bank with each wave's decoded audio and own file. programs_of() takes
them from a shared-model bank, like one a DLS file was read into. Copies hold no archive and work after it closed.

Adding them takes three steps so the slow encoding can run while the target archive stays free for other edits:

1. target_of() reads what the target bank needs. Call it while archive edits are synchronized.
2. prepare_programs() adapts the programs and encodes their waves without touching the archive.
3. PreparedPrograms.apply() adds them as one edit. Call it while edits are synchronized, and only if the archive
   didn't change since target_of().

A wave the target stores as it is keeps its own file: same platform, and the wave version of the target's wave archive.
A wave archive the bank plays that holds the same file already plays it from there. Other waves are encoded.

Settings the target can't store are adapted and ProgramNote values say how. DS banks get what new_bank() makes of the
programs. Wii banks of old RBNK versions get what playable_programs() makes of them.

    >>> copied = copy_programs(source, source.banks[0], [0, 2])
    >>> target = target_of(archive, archive.banks[1], [10, 11], copied)
    >>> notes = prepare_programs(copied, target).apply(archive, archive.banks[1])
"""

import enum
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from typing import Any

from pysar_core.codec import pcm
from pysar_core.codec.audio import Audio
from pysar_core.convert.encoding import encode_file, sample_format_code
from pysar_core.errors import ArgumentError, EditError, NotFoundError, PysarCoreError
from pysar_core.formats import FileKind
from pysar_core.formats.detection import detect
from pysar_core.formats.jaudio import ibnk0
from pysar_core.formats.nitro.sbnk import SNDInstData, SNDInstParam
from pysar_core.formats.nw4r import beta
from pysar_core.formats.support import Target, platform_named
from pysar_core.model import SoundArchive, bank_edits, jaudio_waves, sources, wave_contents
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.families import sound_system
from pysar_core.model.files import WaveArchive
from pysar_core.model.items import Bank, describe
from pysar_core.model.jaudio_waves import EncodedWave
from pysar_core.model.new_files import new_wave_archive
from pysar_core.model.stored_waves import stored_waves
from pysar_core.pasting import jaudio_sources
from pysar_core.pasting.merged_banks import MAX_SDK_VOLUME
from pysar_core.platform import Family, Platform
from pysar_core.rendering.systems import SoundSystem
from pysar_core.sequence.commands import FULL_VOLUME, PAN_CENTER
from pysar_core.sounds import nitro, nitro_banks, sound_formats
from pysar_core.sounds.banks import (
    ALL_VALUES,
    INTERPOLATION_POLYPHASE,
    Instrument,
    Program,
    ProgramKind,
    Zone,
    zones_of,
)
from pysar_core.sounds.banks import Bank as SharedBank
from pysar_core.sounds.jaudio2_writing import plays_like_drums
from pysar_core.sounds.jaudio_programs import DRUM_READING
from pysar_core.sounds.nitro import BankWaves as NitroWaves
from pysar_core.sounds.nitro_banks import WaveData
from pysar_core.sounds.nw4r import playable_programs
from pysar_core.sounds.oscillators import Oscillators
from pysar_core.sounds.programs import program_of
from pysar_core.sounds.waves import DecodedWaves
from pysar_core.versions import Version

HIGHEST_VELOCITY = ALL_VALUES[-1]
# Only these banks store surround pans and interpolation
SURROUND_FAMILIES = (Family.CTR, Family.CAFE)
JAUDIO_FAMILIES = (Family.JAUDIO1, Family.JAUDIO2)
ENVELOPE_FIELDS = ("attack", "hold", "decay", "sustain", "release", "oscillators")


class ProgramChange(enum.Enum):
    """What a target bank stores differently from the programs added to it."""

    VELOCITY_SPLITS = "velocity splits"
    HOLDS = "holds"
    ALTERNATE_ASSIGNMENTS = "alternate assignments"
    IGNORED_RELEASES = "ignored releases"
    PSG_VOLUMES = "PSG volumes"
    PSG_TUNES = "PSG tunes"
    REGION_VOLUMES = "region volumes"
    TUNES = "tunes"
    DRUM_SETS = "drum sets"
    OSCILLATORS = "oscillators"
    MELODIC_PANS = "melodic pans"
    SHARED_ENVELOPES = "shared envelopes"
    DRUM_ENVELOPES = "drum envelopes"
    PLAYED_TO_THE_END = "played to the end"
    CAPPED_VOLUMES = "capped volumes"
    SURROUND_PAN = "surround pan"
    INTERPOLATION = "interpolation"
    MIXED_WAVES = "mixed waves"
    LOWER_RATES = "lower rates"
    OTHER_RATES = "other rates"
    RBNK_VERSION = "RBNK version"
    LEVELS = "levels"
    FILTERED_WAVES = "filtered waves"
    OTHER = "other"


# What JAudio banks store differently, by the settings that change
JAUDIO_CHANGES = {
    ProgramChange.PLAYED_TO_THE_END: ("ignores_note_off",),
    ProgramChange.ALTERNATE_ASSIGNMENTS: ("alternate_assign",),
}

# DS changes of waves rather than programs
WAVE_CHANGES = (ProgramChange.MIXED_WAVES, ProgramChange.LOWER_RATES, ProgramChange.OTHER_RATES)
_DS_WARNINGS = {
    nitro_banks.VELOCITY_SPLITS: ProgramChange.VELOCITY_SPLITS,
    nitro_banks.HOLDS: ProgramChange.HOLDS,
    nitro_banks.ALTERNATE_ASSIGNMENTS: ProgramChange.ALTERNATE_ASSIGNMENTS,
    nitro_banks.IGNORED_RELEASES: ProgramChange.IGNORED_RELEASES,
    nitro_banks.PSG_VOLUMES: ProgramChange.PSG_VOLUMES,
    nitro_banks.PSG_TUNES: ProgramChange.PSG_TUNES,
    nitro_banks.MIXED_WAVES: ProgramChange.MIXED_WAVES,
    nitro_banks.LOWER_RATES: ProgramChange.LOWER_RATES,
    nitro_banks.OTHER_RATES: ProgramChange.OTHER_RATES,
}


@dataclass(frozen=True, slots=True)
class ProgramNote:
    """A change the target bank made to added programs.

    programs are the target's numbers. They're empty for changes of waves. detail is pysar_core's warning text for
    RBNK_VERSION and OTHER, None otherwise.
    """

    change: ProgramChange
    programs: tuple[int, ...] = ()
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class CopiedWave:
    """A wave of copied programs.

    native is the wave's own file in its platform's format, None if it has none. psg is a DS PSG square or the noise as
    SBNK wave data. Those play no archived wave.
    """

    audio: Audio
    native: bytes | None = None
    psg: WaveData | None = None


@dataclass(frozen=True, slots=True)
class CopiedPrograms:
    """Programs to add to a bank with the waves they play.

    programs pairs source numbers with zones whose waves index waves. family and platform are the source's, None for
    a bank read from a DLS file or SoundFont. system is the sound system the source plays on, with its game's gains.
    """

    programs: tuple[tuple[int, tuple[Zone, ...]], ...]
    waves: tuple[CopiedWave, ...]
    family: Family | None = None
    platform: Platform | None = None
    # Source numbers of the drum sets
    drum_sets: frozenset[int] = frozenset()
    system: SoundSystem | None = None


@dataclass(frozen=True, slots=True)
class ProgramTarget:
    """What adding programs needs of a bank. target_of() makes it.

    wave_archive gets new waves, None makes a new one. existing maps wave files the bank can play already to their
    wave archive and index. drum_numbers are the numbers that hold drum sets in a bank that tells kinds by number.
    system is the sound system the target plays on.
    """

    numbers: tuple[int, ...]
    target: Target
    wave_archive: WaveArchive | None
    wave_version: Version | None
    bank_version: Version | None
    existing: dict[bytes, tuple[WaveArchive, int]]
    drum_numbers: range | None = None
    system: SoundSystem | None = None

    @property
    def family(self) -> Family:
        return self.target.family

    @property
    def platform(self) -> Platform:
        return self.target.platform


@dataclass(frozen=True, slots=True)
class PreparedWave:
    """A wave as the target gets it: its file, a DS PSG wave, or one the bank plays already.

    JAudio banks get samples encoded for their wave system instead.
    """

    file: bytes | EncodedWave | None = None
    psg: WaveData | None = None
    found: tuple[WaveArchive, int] | None = None


@dataclass(frozen=True, eq=False, slots=True)
class PreparedPrograms:
    """Programs adapted and encoded for a target bank. prepare_programs() makes them.

    programs pairs target numbers with zones whose waves index waves. split names the programs whose copies a DS key
    split can't hold. Their prepared zones are a region per key already. drum_sets names the target numbers stored as
    drum sets where the bank doesn't tell the kind.
    """

    target: ProgramTarget
    programs: tuple[tuple[int, tuple[Zone, ...]], ...]
    waves: tuple[PreparedWave, ...]
    notes: tuple[ProgramNote, ...]
    split: frozenset[int] = frozenset()
    drum_sets: frozenset[int] = frozenset()

    def apply(self, archive: SoundArchive, bank: Bank) -> list[ProgramNote]:
        """Add the programs and their new waves as one edit.

        New waves go to the target's wave archive, else to a new one.

        Returns:
            The notes, with one on DS key splits stored as drum sets.
        """
        located: dict[int, tuple[WaveArchive, int]] = {}
        drum_sets = []
        with archive.history.edit(f"Add programs to {describe(bank)}"):
            wave_archive = self.target.wave_archive
            for index, wave in enumerate(self.waves):
                if wave.found is not None:
                    located[index] = wave.found
                elif wave.file is not None:
                    if wave_archive is None:
                        wave_archive = new_wave_archive(archive)
                    located[index] = (wave_archive, _added_wave(archive, wave_archive, wave.file))

            for number, zones in self.programs:
                # DS banks number their waves as programs play them. Each program's are numbered right before it's set.
                played = {}
                for index in sorted({zone.instrument.wave for zone in zones}):
                    psg = self.waves[index].psg
                    played[index] = (
                        _psg_number(archive, bank, psg)
                        if psg is not None
                        else bank_edits.instrument_wave(archive, bank, *located[index])
                    )

                program = program_of([_playing(zone, played[zone.instrument.wave]) for zone in zones])
                kind = ProgramKind.DRUM_SET if number in self.drum_sets else None
                bank_edits.set_program(archive, bank, number, program, kind)
                if number in self.split and _kind(archive, bank, number) is ProgramKind.DRUM_SET:
                    drum_sets.append(number)

        notes = list(self.notes)
        if drum_sets:
            notes.append(ProgramNote(ProgramChange.DRUM_SETS, tuple(drum_sets)))

        return notes


def _added_wave(archive: SoundArchive, wave_archive: WaveArchive, wave: bytes | EncodedWave) -> int:
    if isinstance(wave, EncodedWave):
        return jaudio_waves.add_encoded_wave(archive, wave_archive, wave)

    return wave_contents.add_wave(archive, wave_archive, wave)


def needs_drum_set(zones: Iterable[Zone]) -> bool:
    """Check whether a DS key split can't hold the zones, though they aren't a region per key."""
    keys = sorted({(zone.keys.start, zone.keys.stop) for zone in zones})
    return nitro_banks.stored_as_drum_set([range(*each) for each in keys])


def _kind(archive: SoundArchive, bank: Bank, number: int) -> ProgramKind | None:
    return sources.instruments_of(archive, bank).bank.kind(number)


def copy_programs(archive: SoundArchive, bank: Bank, numbers: Sequence[int]) -> CopiedPrograms:
    """Copy programs of a bank with the waves they play.

    Raises:
        NotFoundError: If a program plays nothing.
    """
    played = sources.instruments_of(archive, bank).bank
    waves = played.waves
    # JAudio wave systems keep no wave files a bank of another platform could take
    files = not capabilities_of(archive).wave_systems

    def copied(wave: int) -> CopiedWave:
        psg = waves.psg_data(wave) if isinstance(waves, NitroWaves) else None
        native = None
        if psg is None and files:
            try:
                wave_archive, index = sources.instrument_wave_of(archive, bank, wave)
                native = wave_contents.wave(archive, wave_archive, index)
            except (PysarCoreError, IndexError):
                native = None

        return CopiedWave(waves.audio(wave), native, psg)

    return replace(_taken(played, numbers, copied, archive.family, archive.platform), system=sound_system(archive))


def programs_of(bank: SharedBank, numbers: Sequence[int]) -> CopiedPrograms:
    """Take programs of a shared-model bank with their decoded waves.

    Raises:
        NotFoundError: If a program plays nothing.
    """
    return _taken(bank, numbers, lambda wave: CopiedWave(bank.waves.audio(wave)), None, None)


def _taken(
    bank: SharedBank,
    numbers: Sequence[int],
    wave_of: Callable[[int], CopiedWave],
    family: Family | None,
    platform: Platform | None,
) -> CopiedPrograms:
    indexes: dict[int, int] = {}
    waves: list[CopiedWave] = []
    programs = []
    for number in numbers:
        program = bank.programs[number] if 0 <= number < len(bank.programs) else None
        if program is None:
            raise NotFoundError(f"program {number!r} plays nothing")

        zones = []
        for zone in zones_of(program, number):
            wave = zone.instrument.wave
            if wave not in indexes:
                indexes[wave] = len(waves)
                waves.append(wave_of(wave))

            zones.append(_playing(zone, indexes[wave]))

        programs.append((number, tuple(zones)))

    drum_sets = frozenset(number for number in numbers if bank.kind(number) is ProgramKind.DRUM_SET)
    return CopiedPrograms(tuple(programs), tuple(waves), family, platform, drum_sets)


def target_of(archive: SoundArchive, bank: Bank, numbers: Sequence[int], copied: CopiedPrograms) -> ProgramTarget:
    """Read what adding copied programs at these numbers needs of a bank.

    Raises:
        ArgumentError: If there isn't a number per program.
    """
    if len(numbers) != len(copied.programs):
        raise ArgumentError(f"expected {len(copied.programs)} program numbers, got {len(numbers)}")

    wave_archive = bank_edits.wave_archive_for(archive, bank)
    version = None
    jaudio = capabilities_of(archive).wave_systems
    if wave_archive is not None and not jaudio and wave_contents.wave_count(archive, wave_archive):
        version = detect(wave_contents.wave(archive, wave_archive, 0)).version

    bank_version = None
    if archive.family is Family.NW4R and bank.file is not None:
        bank_version = getattr(bank.file.peek_contents(), "version", None)

    existing: dict[bytes, tuple[WaveArchive, int]] = {}
    if copied.family is archive.family and copied.platform is archive.platform:
        # DS banks play waves of up to four wave archives. The others get new waves from one.
        playable = [wave_archive] if wave_archive is not None else []
        if capabilities_of(archive).bank_wave_archive_slots:
            playable += [each for each in bank.wave_archives if each is not None and each is not wave_archive]

        existing = _existing(archive, playable, [wave.native for wave in copied.waves if wave.native is not None])

    drum_numbers = None
    if jaudio and bank.file is not None and isinstance(bank.file.peek_contents(), ibnk0.Ibnk0):
        drum_numbers = ibnk0.DRUM_SET_PROGRAMS

    system = sound_system(archive)
    return ProgramTarget(
        tuple(numbers), archive.target, wave_archive, version, bank_version, existing, drum_numbers, system
    )


def _existing(
    archive: SoundArchive, wave_archives: list[WaveArchive], files: list[bytes]
) -> dict[bytes, tuple[WaveArchive, int]]:
    archived = sound_formats(archive.family, archive.platform).archived_wave
    wanted: dict[bytes, bytes] = {}
    for file in files:
        try:
            wanted[archived(file)] = file
        except PysarCoreError:
            continue

    lengths = {len(each) for each in wanted}
    found: dict[bytes, tuple[WaveArchive, int]] = {}
    for wave_archive in wave_archives if wanted else ():
        stored = stored_waves(archive, wave_archive)
        # Raw Wii wave data keeps its headers apart
        if stored.headers is not None:
            continue

        for index, wave in enumerate(stored.waves):
            # Waves stay views of the archive's data unless the length matches
            match = wanted.get(bytes(wave)) if len(wave) in lengths else None
            if match is not None:
                found.setdefault(match, (wave_archive, index))

    return found


def prepare_programs(copied: CopiedPrograms, target: ProgramTarget) -> PreparedPrograms:
    """Adapt programs to the target bank and encode their waves. This reads neither archive.

    Raises:
        EditError: If a program would play nothing in the target bank.
    """
    copied, notes = _as_heard(copied, target)
    if target.family is Family.NITRO:
        prepared = _for_ds(copied, target)
    elif target.family in JAUDIO_FAMILIES:
        prepared = _for_jaudio(copied, target)
    else:
        prepared = _for_nintendoware(copied, target)

    return replace(prepared, notes=(*notes, *prepared.notes)) if notes else prepared


def _as_heard(copied: CopiedPrograms, target: ProgramTarget) -> tuple[CopiedPrograms, list[ProgramNote]]:
    """Give programs copied from a JAudio game its level and the dullness of its DSP's resampler.

    The level changes volumes of every target with another level. Only targets without the JAudio DSP get filtered
    waves.
    """
    source, played = copied.system, target.system
    if copied.family not in JAUDIO_FAMILIES or source is None or played is None or source == played:
        return copied, []

    notes = []
    programs = []
    louder = []
    for (number, zones), target_number in zip(copied.programs, target.numbers, strict=True):
        leveled, changed = jaudio_sources.at_level(zones, source, played)
        programs.append((number, leveled))
        if changed:
            louder.append(target_number)

    waves = copied.waves
    if target.family not in JAUDIO_FAMILIES:
        waves = tuple(replace(wave, audio=jaudio_sources.filtered(wave.audio), native=None) for wave in waves)
        notes.append(ProgramNote(ProgramChange.FILTERED_WAVES))

    if louder:
        notes.append(ProgramNote(ProgramChange.LEVELS, tuple(louder)))

    return replace(copied, programs=tuple(programs), waves=waves), notes


def _for_ds(copied: CopiedPrograms, target: ProgramTarget) -> PreparedPrograms:
    # DS programs whose waves all kept their files go in as they are. Others go through new_bank() as a bank of their
    # own, which is read back for its regions.
    numbers = target.numbers
    native = copied.family is target.family and copied.platform is target.platform
    if native and all(wave.psg is not None or wave.native is not None for wave in copied.waves):
        waves = tuple(
            PreparedWave(psg=wave.psg)
            if wave.psg is not None
            else PreparedWave(file=wave.native, found=target.existing.get(wave.native or b""))
            for wave in copied.waves
        )
        kept = tuple(
            (number, tuple(replace(zone, program=number) for zone in zones))
            for number, (_, zones) in zip(numbers, copied.programs, strict=True)
        )
        return PreparedPrograms(target, kept, waves, ())

    shared = SharedBank(
        [program_of(zones) for _, zones in copied.programs], DecodedWaves([wave.audio for wave in copied.waves])
    )
    made = nitro_banks.new_bank(shared, lambda wave: None, sample_format=sample_format_code(None, target.target))
    files = made.waves.waves
    read_waves = NitroWaves(lambda slot: made.waves if slot == 0 else None, [(0, index) for index in range(len(files))])
    read = nitro.bank_of(made.bank, read_waves)
    stored = [PreparedWave(file=nitro.wave_file(each)) for each in files]
    psg: dict[int, int] = {}
    programs = []
    for index, (number, (source, _)) in enumerate(zip(numbers, copied.programs, strict=True)):
        zones = []
        for zone in zones_of(read.programs[index] if index < len(read.programs) else None, number):
            wave = zone.instrument.wave
            if wave >= len(files):
                if wave not in psg:
                    psg[wave] = len(stored)
                    stored.append(PreparedWave(psg=read_waves.psg_data(wave)))
                wave = psg[wave]
            zones.append(_playing(zone, wave))

        if not zones:
            named = platform_named(target.family, target.platform)
            raise EditError(f"program {source} would play nothing in a {named} bank")

        programs.append((number, tuple(zones)))

    notes = _ds_notes(copied, numbers, made.warnings) + _lost(copied, target)
    split = frozenset(
        number for number, (_, zones) in zip(numbers, copied.programs, strict=True) if needs_drum_set(zones)
    )
    return PreparedPrograms(target, tuple(programs), tuple(stored), tuple(notes), split)


def _ds_notes(copied: CopiedPrograms, numbers: Sequence[int], warnings: Iterable[str]) -> list[ProgramNote]:
    # The warnings list program numbers of the bank new_bank() made. Those index copied.programs.
    notes = []
    for warning in warnings:
        message, _, listed = warning.partition(": ")
        change = _DS_WARNINGS.get(message)
        if change is None:
            notes.append(ProgramNote(ProgramChange.OTHER, detail=warning))
        elif change in WAVE_CHANGES:
            notes.append(ProgramNote(change))
        else:
            indexes = [int(each) for each in listed.split(", ") if each.isdigit()]
            notes.append(ProgramNote(change, tuple(numbers[each] for each in indexes if each < len(numbers))))

    volumes, tunes = [], []
    for number, (_, zones) in zip(numbers, copied.programs, strict=True):
        played = [zone.instrument for zone in zones if HIGHEST_VELOCITY in zone.velocities]
        if any(instrument.volume != FULL_VOLUME for instrument in played):
            volumes.append(number)
        if any(instrument.tune != 1.0 for instrument in played):
            tunes.append(number)

    if volumes:
        notes.append(ProgramNote(ProgramChange.REGION_VOLUMES, tuple(volumes)))
    if tunes:
        notes.append(ProgramNote(ProgramChange.TUNES, tuple(tunes)))

    return notes


def _for_nintendoware(copied: CopiedPrograms, target: ProgramTarget) -> PreparedPrograms:
    # The oldest beta banks store mono waves only
    mono = target.bank_version is not None and not beta.WAVE_CHANNELS.available_in(target.bank_version)
    waves = []
    mixed = False
    for wave in copied.waves:
        native = _native(wave, copied, target)
        if native is not None:
            waves.append(PreparedWave(file=native, found=target.existing.get(native)))
        else:
            audio = wave.audio
            if mono and audio.channel_count > 1:
                audio = Audio([pcm.mix_down(audio.channels)], audio.sample_rate, audio.loop)
                mixed = True
            file = encode_file(audio, FileKind.WAVE, target.target, version=target.wave_version)
            waves.append(PreparedWave(file=file))

    loud = []
    programs = []
    for number, (_, zones) in zip(target.numbers, copied.programs, strict=True):
        changed = []
        for zone in zones:
            instrument = replace(zone.instrument, oscillators=None)
            if instrument.volume > MAX_SDK_VOLUME:
                instrument = replace(instrument, volume=MAX_SDK_VOLUME)
                loud.append(number)
            changed.append(replace(zone, program=number, instrument=instrument))

        programs.append((number, changed))

    notes = []
    if loud:
        notes.append(ProgramNote(ProgramChange.CAPPED_VOLUMES, tuple(dict.fromkeys(loud))))

    if mixed:
        detail = f"banks with RBNK version {target.bank_version} store mono waves, so stereo waves were mixed down"
        notes.append(ProgramNote(ProgramChange.RBNK_VERSION, detail=detail))

    if target.bank_version is not None:
        programs = _for_rbnk(programs, target.bank_version, notes)

    stored = tuple((number, tuple(zones)) for number, zones in programs)
    return PreparedPrograms(target, stored, tuple(waves), tuple(notes + _lost(copied, target)))


def _for_jaudio(copied: CopiedPrograms, target: ProgramTarget) -> PreparedPrograms:
    """Adapt programs to a JAudio bank and encode their waves for its wave system."""
    keep_oscillators = copied.family in JAUDIO_FAMILIES
    changes: dict[ProgramChange, list[int]] = {}
    programs = []
    drum_sets = []
    for number, (source, zones) in zip(target.numbers, copied.programs, strict=True):
        if target.drum_numbers is not None:
            drums = number in target.drum_numbers
        else:
            drums = source in copied.drum_sets or (not keep_oscillators and plays_like_drums(program_of(zones) or ()))
        adapted = [replace(zone, program=number) for zone in zones]
        if not keep_oscillators:
            adapted = [replace(zone, instrument=replace(zone.instrument, oscillators=None)) for zone in adapted]

        stored, changed = _for_jaudio_zones(adapted, drums)
        for change in changed:
            changes.setdefault(change, []).append(number)

        programs.append((number, tuple(stored)))
        if drums:
            drum_sets.append(number)

    roots: dict[int, int] = {}
    for _, zones in programs:
        for zone in zones:
            roots.setdefault(zone.instrument.wave, zone.instrument.original_key)

    waves = tuple(
        PreparedWave(file=jaudio_waves.encode_wave(target.family, wave.audio, base_key=roots.get(index)))
        for index, wave in enumerate(copied.waves)
    )
    notes = [ProgramNote(change, tuple(numbers)) for change, numbers in changes.items()]
    notes += _lost(copied, target)
    return PreparedPrograms(target, tuple(programs), waves, tuple(notes), drum_sets=frozenset(drum_sets))


def _for_jaudio_zones(zones: list[Zone], drums: bool) -> tuple[list[Zone], list[ProgramChange]]:
    """Give zones only settings JAudio banks store and say what changed.

    An instrument plays its first region's envelope on all regions. A drum key gets a region per key. It plays the
    pan, release and effects of its first region with the attack, hold, decay and sustain all drum keys read as.
    """
    firsts: dict[int, Instrument] = {}
    adapted = []
    changed = set()
    for zone in zones:
        instrument = zone.instrument
        settings: dict[str, Any] = {"ignores_note_off": False, "alternate_assign": 0, "surround_pan": 0}
        settings["interpolation"] = INTERPOLATION_POLYPHASE
        if drums:
            first = firsts.setdefault(zone.keys.start, instrument)
            settings.update(zip(ENVELOPE_FIELDS[:4], DRUM_READING[:4], strict=True))
            settings.update(pan=first.pan, release=first.release)
        else:
            first = firsts.setdefault(ALL_VALUES.start, instrument)
            settings.update({name: getattr(first, name) for name in ENVELOPE_FIELDS}, pan=PAN_CENTER)

        settings["oscillators"] = _with_shape(instrument.oscillators, first.oscillators, drums)
        made = replace(instrument, **settings)
        for change, names in JAUDIO_CHANGES.items():
            if any(getattr(made, name) != getattr(instrument, name) for name in names):
                changed.add(change)

        if made.pan != instrument.pan:
            changed.add(ProgramChange.DRUM_ENVELOPES if drums else ProgramChange.MELODIC_PANS)

        if _envelope(made) != _envelope(instrument):
            changed.add(ProgramChange.DRUM_ENVELOPES if drums else ProgramChange.SHARED_ENVELOPES)

        keys = [range(key, key + 1) for key in zone.keys] if drums else [zone.keys]
        adapted += [replace(zone, keys=each, instrument=made) for each in keys]

    return adapted, sorted(changed, key=list(ProgramChange).index)


def _with_shape(own: Oscillators | None, first: Oscillators | None, drums: bool) -> Oscillators | None:
    """Return a region's oscillators with the first region's slots and effects. A drum key's keep their slots."""
    if own is None or first is None:
        return own if drums else first

    return replace(own, effects=first.effects) if drums else replace(own, slots=first.slots, effects=first.effects)


def _envelope(instrument: Instrument) -> tuple[object, ...]:
    shape = instrument.oscillators
    stored = None if shape is None else (shape.slots, shape.effects)
    return (*(getattr(instrument, name) for name in ENVELOPE_FIELDS[:-1]), stored)


def _native(wave: CopiedWave, copied: CopiedPrograms, target: ProgramTarget) -> bytes | None:
    if wave.native is None or copied.family is not target.family or copied.platform is not target.platform:
        return None

    if target.wave_version is None:
        return wave.native

    try:
        version = detect(wave.native).version
    except PysarCoreError:
        return None

    return wave.native if version == target.wave_version else None


def _for_rbnk(
    programs: list[tuple[int, list[Zone]]], version: Version, notes: list[ProgramNote]
) -> list[tuple[int, list[Zone]]]:
    playable: list[Program | None] = [None] * (max(number for number, _ in programs) + 1)
    for number, zones in programs:
        playable[number] = program_of(zones)

    changed, warnings, _ = playable_programs(playable, version)
    notes.extend(ProgramNote(ProgramChange.RBNK_VERSION, detail=warning) for warning in warnings)
    return [(number, zones_of(changed[number], number)) for number, _ in programs]


def _lost(copied: CopiedPrograms, target: ProgramTarget) -> list[ProgramNote]:
    notes = []
    numbers = target.numbers
    if copied.family in SURROUND_FAMILIES and target.family not in SURROUND_FAMILIES:
        for change, field, default in (
            (ProgramChange.SURROUND_PAN, "surround_pan", 0),
            (ProgramChange.INTERPOLATION, "interpolation", INTERPOLATION_POLYPHASE),
        ):
            lost = [
                number
                for number, (_, zones) in zip(numbers, copied.programs, strict=True)
                if any(getattr(zone.instrument, field) != default for zone in zones)
            ]
            if lost:
                notes.append(ProgramNote(change, tuple(lost)))

    if target.family not in JAUDIO_FAMILIES:
        oscillators = [
            number
            for number, (_, zones) in zip(numbers, copied.programs, strict=True)
            if any(zone.instrument.oscillators is not None for zone in zones)
        ]
        if oscillators:
            notes.append(ProgramNote(ProgramChange.OSCILLATORS, tuple(oscillators)))

    return notes


def _psg_number(archive: SoundArchive, bank: Bank, psg: WaveData) -> int:
    waves = sources.instruments_of(archive, bank).bank.waves
    inst_type, wave = psg
    number = waves.index_of(SNDInstData(inst_type, SNDInstParam(wave=wave))) if isinstance(waves, NitroWaves) else None
    if number is None:
        raise EditError(f"{describe(bank)} can't play PSG waves")

    return number


def _playing(zone: Zone, wave: int) -> Zone:
    return replace(zone, instrument=replace(zone.instrument, wave=wave))
