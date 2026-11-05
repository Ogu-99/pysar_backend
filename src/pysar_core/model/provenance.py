"""Track archive items and file contents added by an editor.

Provenance distinguishes additions from the original game's data for safe
mode. Item marks use object identity, while file contents use their owner
and position. The mutation functions record marks through History so undo
restores them alongside the edits they describe. Archive trailers preserve
these marks when supported by the format.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pysar_core.formats.pysar_trailer import Status
from pysar_core.model.files import SoundFile, WaveArchive
from pysar_core.model.items import Bank, Group, GroupFile

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


@dataclass(eq=False, slots=True)
class Provenance:
    """Marks used by safe mode to recognize additions.

    Contents of an added bank or file count as added without individual
    marks. Otherwise, marks follow positions and must be renumbered when
    indexed content is removed.
    """

    items: frozenset[object] = frozenset()
    group_items: frozenset[tuple[Group, GroupFile]] = frozenset()
    instruments: frozenset[tuple[Bank, int]] = frozenset()
    zones: frozenset[tuple[Bank, int, int]] = frozenset()
    waves: frozenset[tuple[SoundFile, int]] = frozenset()
    wave_sound_entries: frozenset[tuple[SoundFile, int]] = frozenset()
    # Whether the archive had Pysar's trailer when it was opened
    trailer: Status = Status.NONE

    def added(self, item: object) -> bool:
        return item in self.items

    def added_group_item(self, group: Group, file: GroupFile) -> bool:
        return (group, file) in self.group_items

    def added_instrument(self, bank: Bank, program: int) -> bool:
        return bank in self.items or (bank, program) in self.instruments

    def added_zone(self, bank: Bank, program: int, zone: int) -> bool:
        added = self.added_instrument(bank, program)
        return added or (bank, program, zone) in self.zones

    def added_wave(self, file: SoundFile, index: int) -> bool:
        return file in self.items or (file, index) in self.waves

    def added_wave_sound_entry(self, file: SoundFile, index: int) -> bool:
        return file in self.items or (file, index) in self.wave_sound_entries


def mark(archive: "SoundArchive", item: object) -> None:
    """Mark an item as added."""
    _add(archive, "items", item)


def mark_group_item(archive: "SoundArchive", group: Group, file: GroupFile) -> None:
    _add(archive, "group_items", (group, file))


def mark_wave(archive: "SoundArchive", wave_archive: WaveArchive, index: int) -> None:
    """Mark a wave as added, for every file that plays its wave archive."""
    for file in archive.files_using(wave_archive):
        _add(archive, "waves", (file, index))


def mark_wave_sound_entry(archive: "SoundArchive", file: SoundFile, index: int) -> None:
    _add(archive, "wave_sound_entries", (file, index))


def renumber_waves(archive: "SoundArchive", wave_archive: WaveArchive, index: int) -> None:
    """Take note that a wave was removed, which moves the later ones down."""
    owners = set(archive.files_using(wave_archive))
    _renumber(archive, "waves", owners, index)


def renumber_wave_sound_entries(archive: "SoundArchive", file: SoundFile, index: int) -> None:
    """Take note that an entry was removed, which moves the later ones down."""
    _renumber(archive, "wave_sound_entries", {file}, index)


def mark_instrument(archive: "SoundArchive", bank: Bank, program: int) -> None:
    """Mark the instrument of a bank's program as added with all its zones."""
    _add(archive, "instruments", (bank, program))
    _set_zones(archive, bank, program, ())


def mark_zones(archive: "SoundArchive", bank: Bank, program: int, zones: Iterable[int]) -> None:
    """Mark these zones of a bank's program as added"""
    _set_zones(archive, bank, program, zones)


def move_instrument(archive: "SoundArchive", bank: Bank, program: int, to: int) -> None:
    """Take note that the instrument of a bank's program moved to another."""
    provenance = archive.provenance
    instruments = {
        (each, to if each is bank and number == program else number)
        for each, number in provenance.instruments
    }
    zones = {
        (each, to if each is bank and number == program else number, zone)
        for each, number, zone in provenance.zones
    }
    archive.history.set(provenance, "instruments", frozenset(instruments))
    archive.history.set(provenance, "zones", frozenset(zones))


def forget_instrument(archive: "SoundArchive", bank: Bank, program: int) -> None:
    """Forget the marks of a bank's program which plays nothing anymore."""
    provenance = archive.provenance
    instruments = provenance.instruments - {(bank, program)}
    archive.history.set(provenance, "instruments", instruments)
    _set_zones(archive, bank, program, ())


def forget_instruments(archive: "SoundArchive", bank: Bank) -> None:
    """Treat a bank's replacement file as original data for safe mode."""
    provenance = archive.provenance
    instruments = {mark for mark in provenance.instruments if mark[0] is not bank}
    zones = {mark for mark in provenance.zones if mark[0] is not bank}
    archive.history.set(provenance, "instruments", frozenset(instruments))
    archive.history.set(provenance, "zones", frozenset(zones))


def _add(archive: "SoundArchive", kind: str, mark: object) -> None:
    marks = getattr(archive.provenance, kind)
    if mark not in marks:
        archive.history.set(archive.provenance, kind, marks | {mark})


def _set_zones(archive: "SoundArchive", bank: Bank, program: int, zones: Iterable[int]) -> None:
    provenance = archive.provenance
    marks = {
        mark for mark in provenance.zones if mark[0] is not bank or mark[1] != program
    }
    marks |= {(bank, program, zone) for zone in zones}
    archive.history.set(provenance, "zones", frozenset(marks))


def _renumber(archive: "SoundArchive", kind: str, owners: set[SoundFile], removed: int) -> None:
    marks = set()
    for owner, index in getattr(archive.provenance, kind):
        if owner not in owners or index < removed:
            marks.add((owner, index))
        elif index > removed:
            marks.add((owner, index - 1))

    archive.history.set(archive.provenance, kind, frozenset(marks))
