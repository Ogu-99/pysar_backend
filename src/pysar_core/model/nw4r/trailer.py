"""Translate Wii provenance trailers between table indices and model identities.

provenance_of() resolves marks against loaded items and readable file contents. marks_of() numbers additions that
still exist. Invalid references are omitted so removed content does not retain an addition mark.
"""

from collections.abc import Sequence
from typing import TYPE_CHECKING

from pysar_core.errors import PysarCoreError
from pysar_core.formats.nw4r.rbnk import Rbnk, Region
from pysar_core.formats.nw4r.rwsd import Rwsd
from pysar_core.formats.pysar_trailer import Kind, Trailer
from pysar_core.model.files import RawWaveData, SoundFile, StoredFile
from pysar_core.model.items import Bank, Group
from pysar_core.model.provenance import Provenance
from pysar_core.sounds.nw4r import region_areas

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


def provenance_of(archive: "SoundArchive", trailer: Trailer) -> Provenance:
    """Resolve trailer indices to existing items and readable content positions."""
    marks = trailer.marks
    tables = _tables(archive)
    items: set[object] = set()
    for kind, table in tables.items():
        items |= {table[number] for (number,) in marks.get(kind, ()) if number < len(table)}

    banks, files, groups = archive.banks, archive.files, archive.groups
    group_items = {
        (groups[group], files[file])
        for group, file in marks.get(Kind.GROUP_ITEM, ())
        if group < len(groups) and file < len(files) and _stores(groups[group], files[file])
    }
    instruments = {
        (banks[bank], program)
        for bank, program in marks.get(Kind.INSTRUMENT, ())
        if bank < len(banks) and _instrument(banks[bank], program) is not None
    }
    zones = {
        (banks[bank], program, zone)
        for bank, program, zone in marks.get(Kind.ZONE, ())
        if bank < len(banks) and zone < _zone_count(_instrument(banks[bank], program))
    }
    waves = {
        (files[file], wave)
        for file, wave in marks.get(Kind.WAVE, ())
        if file < len(files) and wave < _wave_count(files[file])
    }
    entries = {
        (files[file], entry)
        for file, entry in marks.get(Kind.WAVE_SOUND_ENTRY, ())
        if file < len(files) and entry < _entry_count(files[file])
    }
    return Provenance(
        frozenset(items),
        frozenset(group_items),
        frozenset(instruments),
        frozenset(zones),
        frozenset(waves),
        frozenset(entries),
        trailer.status,
    )


def marks_of(archive: "SoundArchive") -> dict[Kind, set[tuple[int, ...]]]:
    """Number surviving additions and omit references to removed content."""
    provenance = archive.provenance
    marks: dict[Kind, set[tuple[int, ...]]] = {}
    for kind, table in _tables(archive).items():
        numbers = {item: number for number, item in enumerate(table)}
        found: set[tuple[int, ...]] = {(numbers[item],) for item in provenance.items if item in numbers}
        marks[kind] = found

    banks = {bank: number for number, bank in enumerate(archive.banks)}
    files = {file: number for number, file in enumerate(archive.files)}
    groups = {group: number for number, group in enumerate(archive.groups)}
    marks[Kind.GROUP_ITEM] = {
        (groups[group], files[file])
        for group, file in provenance.group_items
        if group in groups and file in files and _stores(group, file)
    }
    marks[Kind.INSTRUMENT] = {
        (banks[bank], program)
        for bank, program in provenance.instruments
        if bank in banks and _instrument(bank, program) is not None
    }
    marks[Kind.ZONE] = {
        (banks[bank], program, zone)
        for bank, program, zone in provenance.zones
        if bank in banks and zone < _zone_count(_instrument(bank, program))
    }
    marks[Kind.WAVE] = {
        (files[file], wave) for file, wave in provenance.waves if file in files and wave < _wave_count(file)
    }
    marks[Kind.WAVE_SOUND_ENTRY] = {
        (files[file], entry)
        for file, entry in provenance.wave_sound_entries
        if file in files and entry < _entry_count(file)
    }
    return marks


def _tables(archive: "SoundArchive") -> dict[Kind, Sequence[object]]:
    return {
        Kind.SOUND: archive.sounds,
        Kind.BANK: archive.banks,
        Kind.PLAYER: archive.players,
        Kind.GROUP: archive.groups,
        Kind.FILE: archive.files,
    }


def _stores(group: Group, file: SoundFile) -> bool:
    return any(entry.file is file for entry in group.items)


def _instrument(bank: Bank, program: int) -> Region | None:
    contents = _contents(bank.file)
    if not isinstance(contents, Rbnk) or not 0 <= program < len(contents.instruments):
        return None

    return contents.instruments[program]


def _zone_count(region: Region | None) -> int:
    return len(region_areas(region))


def _wave_count(file: SoundFile) -> int:
    wave_archive = file.wave_archive
    if wave_archive is None:
        return 0

    # Early bank and wave-sound files carry the metadata for their raw samples.
    owner = file if isinstance(wave_archive, RawWaveData) else wave_archive
    waves = getattr(_contents(owner), "waves", None)
    return len(waves) if waves is not None else 0


def _entry_count(file: SoundFile) -> int:
    contents = _contents(file)
    return len(contents.wsds) if isinstance(contents, Rwsd) else 0


def _contents(file: StoredFile | None) -> object:
    if file is None:
        return None

    try:
        return file.peek_contents()
    except PysarCoreError:
        return None
