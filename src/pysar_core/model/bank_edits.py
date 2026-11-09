"""Edit bank programs and their wave references.

Program edits update group copies and record changes in archive history. Wave numbering follows the archive family.
Provenance preserves the key and velocity ranges used by the original game.
"""

from dataclasses import replace
from typing import TYPE_CHECKING, Any

from pysar_core.errors import EditError, WriteError
from pysar_core.formats.jaudio import ibnk, ibnk0
from pysar_core.formats.nw import bnk
from pysar_core.formats.nw.common import ItemType, make_item_id
from pysar_core.formats.nw.notes import WaveId
from pysar_core.model import (
    jaudio_programs,
    jaudio_waves,
    provenance,
    sources,
    wave_archive_lists,
    wave_contents,
    wave_systems,
)
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.edit_checks import check_references_to, index_of
from pysar_core.model.families import archive_format
from pysar_core.model.files import SoundFile, WaveArchive
from pysar_core.model.items import Bank, describe
from pysar_core.model.jaudio_waves import EncodedWave
from pysar_core.model.wave_archive_numbers import bank_slots, relayout_wave_ids, wave_archives_named_by
from pysar_core.model.wave_contents import formats_of
from pysar_core.sequence.interpreter import MAX_PROGRAM
from pysar_core.sounds import banks, sound_formats
from pysar_core.sounds.banks import DEFAULT_ORIGINAL_KEY, Area, Instrument, Program, ProgramKind, overlap, zones_of
from pysar_core.sounds.jaudio1_banks import NumberedWaves
from pysar_core.sounds.jaudio2_banks import PROGRAMS as JAUDIO_PROGRAMS
from pysar_core.sounds.nitro import BankWaves
from pysar_core.sounds.programs import check_program, covers, single_zone, with_instruments
from pysar_core.sounds.waves import DecodedWaves

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

PROGRAMS = range(MAX_PROGRAM + 1)


def add_bank(archive: "SoundArchive", name: str | None, index: int | None = None) -> Bank:
    """Create an empty bank and its required companion files as one undoable edit."""
    empty = banks.Bank([], DecodedWaves([]))
    formats = sound_formats(archive.family, archive.platform)
    files = formats.write_bank(empty, archive.target)
    file = SoundFile(files.bank)
    capabilities = capabilities_of(archive)
    if capabilities.archive_banks:
        used = wave_systems.numbered_banks(archive)
        file.contents.bank_id = next(number for number in range(len(used) + 1) if number not in used)

    bank = Bank(name, file)
    with archive.history.edit(f"Add {describe(bank)}"):
        archive.add(file)
        archive.add(bank, index)
        if capabilities.wave_systems or not capabilities.wave_archive_items:
            store = archive_format(archive.family, archive.platform).replace_with_waves
            store(archive, file, file.data, files.waves)

    return bank


def set_program(
    archive: "SoundArchive", bank: Bank, number: int, program: Program | None, kind: ProgramKind | None = None
) -> None:
    """Replace a program while preserving its original instrument kind when possible.

    Args:
        number: Program number from 0 through MAX_PROGRAM.
        program: Regions using the bank's wave numbering. None clears the program.
        kind: The kind to store the program as where the bank doesn't tell one for the number yet.

    Raises:
        EditError: If the program uses unavailable waves or cannot be stored by the bank format.
    """
    program = program or None
    _check_number(number)
    if program is not None:
        check_program(program)

    files = _bank_files(archive, bank)
    file = files[0]
    numbering = _numbering(archive, bank, file)
    _check_waves(archive, file, numbering, program)
    # Formats can store a program in more than one way, like Wii banks' index and range tables
    if _played(archive, bank, number) == program:
        return

    areas = _zone_areas(file, file.contents, number)
    game_areas = [area for zone, area in enumerate(areas) if not archive.provenance.added_zone(bank, number, zone)]
    kind = formats_of(file).program_kind(file.contents, number) or kind
    with archive.history.edit(f"Change program {number} of {describe(bank)}"):
        named = wave_archives_named_by(file)
        regions = _stored_programs(archive, files, numbering, number, program, kind)
        if all(region is _region(each, number) for each, region in zip(files, regions, strict=True)):
            return

        for each, region in zip(files, regions, strict=True):
            _store(archive, each, number, region)

        wave_archive_lists.follow(archive, file, named)
        new_areas = _zone_areas(file, file.contents, number)
        _mark(archive, bank, number, areas, game_areas, new_areas)


def program_numbers(bank: Bank, kind: ProgramKind | None = None) -> range:
    """Return the program numbers a bank can hold a program of a kind at.

    Version 0 JAudio banks keep instruments and drum sets at numbers of their own. Version 1 ones play 0-239.
    """
    file = bank.file
    contents = None if file is None or file.is_external or file.is_empty else file.peek_contents()
    if isinstance(contents, ibnk0.Ibnk0):
        return ibnk0.DRUM_SET_PROGRAMS if kind is ProgramKind.DRUM_SET else ibnk0.INSTRUMENT_PROGRAMS

    if isinstance(contents, ibnk.Ibnk):
        return range(min(JAUDIO_PROGRAMS, len(PROGRAMS)))

    return PROGRAMS


def move_program(archive: "SoundArchive", bank: Bank, number: int, to: int) -> None:
    """Move an instrument into an empty program slot and move its provenance marks."""
    _check_number(to)
    files = _bank_files(archive, bank)
    if _played(archive, bank, number) is None:
        raise EditError(f"program {number!r} of {describe(bank)} plays nothing")

    # Banks may keep records that play nothing, like the DS's null instruments
    if _played(archive, bank, to) is not None:
        raise EditError(f"program {to!r} of {describe(bank)} already plays an instrument")

    with archive.history.edit(f"Move program {number} of {describe(bank)}"):
        for each in files:
            region = _region(each, number)
            _store(archive, each, to, region)
            _store(archive, each, number, None)

        provenance.move_instrument(archive, bank, number, to)


def instrument_wave(archive: "SoundArchive", bank: Bank, wave_archive: WaveArchive, index: int) -> int:
    """Return the number used by this bank to address a wave.

    The call can add a DS archive slot or extend a newer bank's wave-ID table. These changes are undoable.
    Wii and JAudio banks require a wave archive already associated with the bank.
    """
    file = _bank_files(archive, bank)[0]
    if capabilities_of(archive).bank_wave_archive_slots:
        return _slot_wave(archive, bank, file, wave_archive, index)

    if capabilities_of(archive).wave_systems:
        return _system_wave(archive, bank, wave_archive, index)

    newer = capabilities_of(archive).wave_archive_items
    if not newer and wave_archive is not file.wave_archive:
        raise EditError(f"cannot assign a wave outside the wave archive of {describe(bank)}")

    count = wave_contents.wave_count(archive, wave_archive)
    if not 0 <= index < count:
        raise EditError(f"wave index {index!r} is outside {describe(wave_archive)} with {count!r} waves")

    if not newer:
        return index

    contents = file.contents
    archive_number = index_of(archive.wave_archives, wave_archive)
    archive_id = make_item_id(ItemType.WAVE_ARCHIVE, archive_number)
    wave_ids = bnk.wave_ids_of(contents)
    known = len(wave_ids.table)
    number = wave_ids.add(WaveId(archive_id, index))
    if number == known:
        with archive.history.edit(f"Let {describe(bank)} play a wave"):
            named = wave_archives_named_by(file)
            archive.history.set(contents.layout, "wave_ids", wave_ids.table)
            wave_archive_lists.follow(archive, file, named)

    return number


def _slot_wave(archive: "SoundArchive", bank: Bank, file: SoundFile, wave_archive: WaveArchive, index: int) -> int:
    count = wave_contents.wave_count(archive, wave_archive)
    if not 0 <= index < count:
        raise EditError(f"wave index {index!r} is outside {describe(wave_archive)} with {count!r} waves")

    slots = bank_slots(bank)
    pairs = zip(slots, bank.wave_archives, strict=True)
    slot = next((slot for slot, each in pairs if each is wave_archive), None)
    number = None if slot is None else _bank_waves(archive, bank).number_of(slot, index)
    if number is not None:
        return number

    with archive.history.edit(f"Let {describe(bank)} play a wave"):
        slot = wave_archive_lists.slot_for(archive, bank, wave_archive)
        contents = file.contents
        unplayed = [*contents.unplayed_waves, (slot, index)]
        archive.history.set(contents, "unplayed_waves", unplayed)
        number = _bank_waves(archive, bank).number_of(slot, index)

    if number is None:
        raise EditError(f"cannot assign wave index {index!r} to {describe(bank)}")

    return number


def _system_wave(archive: "SoundArchive", bank: Bank, wave_archive: WaveArchive, index: int) -> int:
    if not any(each is wave_archive for each in bank.wave_archives):
        raise EditError(f"cannot assign a wave outside the wave system of {describe(bank)}")

    wave_id = jaudio_waves.wave_id(archive, wave_archive, index)
    waves = sources.instruments_of(archive, bank).bank.waves
    if not isinstance(waves, NumberedWaves):
        return wave_id

    # JAudio1 banks number the waves of all their wave systems one after another
    system = jaudio_waves.wave_place(archive, wave_archive).system
    number = waves.number(system.wsys_id, wave_id)
    if number is None:
        raise EditError(f"{describe(bank)} plays no wave system with wave {wave_id!r}")

    return number


def _bank_waves(archive: "SoundArchive", bank: Bank) -> BankWaves:
    waves = sources.instruments_of(archive, bank).bank.waves
    if not isinstance(waves, BankWaves):
        raise EditError(f"cannot read DS wave slots from {describe(bank)}")

    return waves


def wave_archive_for(archive: "SoundArchive", bank: Bank) -> WaveArchive | None:
    """Return the default destination for a new bank wave or None if no archive is assigned."""
    check_references_to(archive, bank)
    capabilities = capabilities_of(archive)
    if capabilities.wave_systems:
        return bank.wave_archives[0] if bank.wave_archives else None

    file = _bank_files(archive, bank)[0]
    if not capabilities.wave_archive_items:
        return file.wave_archive

    if bank.wave_archives:
        return bank.wave_archives[0]

    named = sorted(wave_archives_named_by(file))
    return archive.wave_archives[named[0]] if named else None


def add_wave_program(
    archive: "SoundArchive",
    bank: Bank,
    number: int,
    wave_archive: WaveArchive,
    wave: bytes,
    original_key: int = DEFAULT_ORIGINAL_KEY,
) -> None:
    """Append a wave and create a program that plays it across all keys.

    Args:
        original_key: MIDI key at which the wave plays at its recorded pitch.
    """
    with archive.history.edit(f"Add program {number} to {describe(bank)}"):
        index = wave_contents.add_wave(archive, wave_archive, wave)
        played = instrument_wave(archive, bank, wave_archive, index)
        instrument = Instrument(played, original_key=original_key)
        set_program(archive, bank, number, single_zone(instrument))


def add_bank_wave(archive: "SoundArchive", bank: Bank, wave_archive: WaveArchive, wave: bytes | EncodedWave) -> int:
    """Add an encoded wave to a wave archive the bank plays and return the bank's number for it.

    Args:
        wave: A wave file, or for JAudio banks a jaudio_waves.encode_wave() result.
    """
    with archive.history.edit(f"Add a wave to {describe(bank)}"):
        if isinstance(wave, EncodedWave):
            index = jaudio_waves.add_encoded_wave(archive, wave_archive, wave)
        else:
            index = wave_contents.add_wave(archive, wave_archive, wave)

        return instrument_wave(archive, bank, wave_archive, index)


GameNotes = dict[int, list[Area]]


def game_notes(archive: "SoundArchive", bank: Bank) -> GameNotes:
    """Return original key and velocity ranges by program number. Added zones are omitted."""
    peeked = _peeked_bank(bank)
    if peeked is None:
        return {}

    file, contents = peeked
    marks = archive.provenance
    notes = {}
    for number in range(len(_instruments(file, contents))):
        if marks.added_instrument(bank, number):
            continue

        areas = [
            area
            for zone, area in enumerate(_zone_areas(file, contents, number))
            if not marks.added_zone(bank, number, zone)
        ]
        if areas:
            notes[number] = areas

    return notes


def program_without(bank: Bank, notes: GameNotes) -> int | None:
    """Return the first program that no longer covers its original ranges or None if all remain covered."""
    peeked = _peeked_bank(bank)
    for number, areas in notes.items():
        played = [] if peeked is None else _zone_areas(*peeked, number)
        if not all(_plays(played, area) for area in areas):
            return number

    return None


def _peeked_bank(bank: Bank) -> tuple[SoundFile, Any] | None:
    file = bank.file
    if file is None or file.is_external or file.is_empty:
        return None

    contents = file.peek_contents()
    if formats_of(file).bank_instruments(contents) is None:
        return None

    return file, contents


def _plays(played: list[Area], area: Area) -> bool:
    keys, velocities = area
    for key in keys:
        ranges = [each for zone_keys, each in played if key in zone_keys]
        if not covers(sorted(ranges, key=lambda values: values.start), velocities):
            return False

    return True


def _bank_files(archive: "SoundArchive", bank: Bank) -> list[SoundFile]:
    check_references_to(archive, bank)
    file = bank.file
    if file is None or file.is_external or file.is_empty:
        raise EditError(f"cannot edit {describe(bank)} without a bank file held in the archive")

    files = [file, *archive.group_copies(file)]
    for each in files:
        if formats_of(each).bank_instruments(each.contents) is None:
            raise EditError(f"cannot edit {describe(bank)} because its file is not a bank")

    return files


def _numbering(archive: "SoundArchive", bank: Bank, file: SoundFile) -> Any:
    if capabilities_of(archive).bank_wave_archive_slots:
        return _bank_waves(archive, bank)

    if capabilities_of(archive).wave_systems:
        return sources.instruments_of(archive, bank).bank.waves

    return file.contents


def _stored_programs(
    archive: "SoundArchive",
    files: list[SoundFile],
    numbering: Any,
    number: int,
    program: Program | None,
    kind: ProgramKind | None,
) -> list[Any]:
    file = files[0]
    regions = []
    for each in files:
        played = program
        if program is not None and each.wave_archive is not file.wave_archive:
            played = _with_waves_of(archive, file, each, program)

        stored_region = formats_of(each).stored_region
        replaced = _region(each, number)
        try:
            jaudio_programs.add_envelope_tables(archive.history, each.contents, played, numbering, kind, replaced)
            regions.append(stored_region(played, numbering, each.contents, kind, replaced))
        except WriteError as error:
            raise EditError(f"cannot store program in {describe(each)}") from error

    return regions


def _with_waves_of(archive: "SoundArchive", file: SoundFile, copy: SoundFile, program: Program) -> Program:
    theirs = copy.wave_archive
    if file.wave_archive is None or theirs is None:
        raise EditError("cannot map bank waves because a group copy has no wave archive")

    ours = wave_contents.waves(archive, file.wave_archive)
    numbers: dict[bytes, int] = {}
    for number, wave in enumerate(wave_contents.waves(archive, theirs)):
        numbers.setdefault(wave, number)

    def same_wave(instrument: Instrument) -> Instrument:
        wave = ours[instrument.wave]
        number = numbers.get(wave)
        if number is None:
            # A group's wave archive holds only the waves its banks play, like in New Super Mario Bros. Wii
            number = wave_contents.add_wave(archive, theirs, wave)
            numbers[wave] = number

        return replace(instrument, wave=number)

    return with_instruments(program, same_wave)


def _store(archive: "SoundArchive", file: SoundFile, number: int, region: Any) -> None:
    contents = file.contents
    instruments = _instruments(file, contents)
    if region is None and number >= len(instruments):
        return

    while len(instruments) <= number:
        archive.history.append(instruments, None)

    replaced = instruments[number]
    archive.history.replace(instruments, number, region)
    relayout_wave_ids(archive.history, contents)
    jaudio_programs.settle(archive.history, contents, number, replaced)


def _zone_areas(file: SoundFile, contents: Any, number: int) -> list[Area]:
    return formats_of(file).zone_areas(contents, number)


def _mark(
    archive: "SoundArchive", bank: Bank, number: int, areas: list[Area], game_areas: list[Area], new_areas: list[Area]
) -> None:
    if not new_areas:
        provenance.forget_instrument(archive, bank, number)
    elif not areas:
        provenance.mark_instrument(archive, bank, number)
    elif not archive.provenance.added_instrument(bank, number):
        added = [
            zone
            for zone, area in enumerate(new_areas)
            if not any(_overlaps(area, game_area) for game_area in game_areas)
        ]
        provenance.mark_zones(archive, bank, number, added)


def _overlaps(first: Area, second: Area) -> bool:
    keys = overlap(first[0], second[0])
    return bool(keys) and bool(overlap(first[1], second[1]))


def _played(archive: "SoundArchive", bank: Bank, number: int) -> Program | None:
    programs = sources.instruments_of(archive, bank).bank.programs
    return programs[number] if 0 <= number < len(programs) else None


def _region(file: SoundFile, number: int) -> Any:
    instruments = _instruments(file, file.contents)
    return instruments[number] if 0 <= number < len(instruments) else None


def _instruments(file: SoundFile, contents: Any) -> list[Any]:
    instruments = formats_of(file).bank_instruments(contents)
    if instruments is None:
        raise EditError(f"cannot edit programs in {describe(file)} because it is not a bank")

    return instruments


def _check_number(number: int) -> None:
    if number not in PROGRAMS:
        last = PROGRAMS[-1]
        raise EditError(f"program number must be {PROGRAMS.start}-{last}, got {number!r}")


def _check_waves(archive: "SoundArchive", file: SoundFile, numbering: Any, program: Program | None) -> None:
    capabilities = capabilities_of(archive)
    if capabilities.bank_wave_archive_slots or capabilities.wave_systems:
        count = len(numbering)
    elif capabilities_of(archive).wave_archive_items:
        count = len(bnk.wave_ids_of(file.contents).table)
    elif file.wave_archive is not None:
        count = wave_contents.wave_count(archive, file.wave_archive)
    else:
        count = 0

    for zone in zones_of(program):
        wave = zone.instrument.wave
        if not 0 <= wave < count:
            raise EditError(f"wave index {wave!r} is outside the bank with {count!r} waves")
