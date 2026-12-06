"""Track archive items and file contents added by an editor.

Provenance tells an editor's additions apart from the original game's data.
Items are marked by identity. Content marks use the owning file and position.
Mutations use History so undo restores the marks with their edits. Supported
archive formats store these marks in editor trailers.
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
    """Record which items and contents an editor added to the archive.

    All contents of an added bank or file count as added. Individual content marks must follow index changes.
    """

    items: frozenset[object] = frozenset()
    group_items: frozenset[tuple[Group, GroupFile]] = frozenset()
    instruments: frozenset[tuple[Bank, int]] = frozenset()
    zones: frozenset[tuple[Bank, int, int]] = frozenset()
    waves: frozenset[tuple[SoundFile, int]] = frozenset()
    wave_sound_entries: frozenset[tuple[SoundFile, int]] = frozenset()
    # Opening records the trailer status even when none of its marks could be used.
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
    _add(archive, "items", item)


def mark_group_item(archive: "SoundArchive", group: Group, file: GroupFile) -> None:
    _add(archive, "group_items", (group, file))


def mark_wave(archive: "SoundArchive", wave_archive: WaveArchive, index: int) -> None:
    """Mark the wave in every file that references its archive."""
    for file in archive.files_using(wave_archive):
        _add(archive, "waves", (file, index))


def mark_wave_sound_entry(archive: "SoundArchive", file: SoundFile, index: int) -> None:
    _add(archive, "wave_sound_entries", (file, index))


def renumber_waves(archive: "SoundArchive", wave_archive: WaveArchive, index: int) -> None:
    """Remove the deleted wave's marks and shift all later wave indices down."""
    owners = set(archive.files_using(wave_archive))
    _renumber(archive, "waves", owners, index)


def renumber_wave_sound_entries(archive: "SoundArchive", file: SoundFile, index: int) -> None:
    """Remove the deleted entry's mark and shift later entry indices down."""
    _renumber(archive, "wave_sound_entries", {file}, index)


def mark_instrument(archive: "SoundArchive", bank: Bank, program: int) -> None:
    """Mark a whole instrument as added and discard its redundant zone marks."""
    _add(archive, "instruments", (bank, program))
    _set_zones(archive, bank, program, ())


def mark_zones(archive: "SoundArchive", bank: Bank, program: int, zones: Iterable[int]) -> None:
    """Replace the set of added zones for one program."""
    _set_zones(archive, bank, program, zones)


def move_instrument(archive: "SoundArchive", bank: Bank, program: int, to: int) -> None:
    """Move instrument and zone marks to the destination program number."""
    provenance = archive.provenance
    instruments = {
        (each, to if each is bank and number == program else number) for each, number in provenance.instruments
    }
    zones = {
        (each, to if each is bank and number == program else number, zone) for each, number, zone in provenance.zones
    }
    archive.history.set(provenance, "instruments", frozenset(instruments))
    archive.history.set(provenance, "zones", frozenset(zones))


def forget_instrument(archive: "SoundArchive", bank: Bank, program: int) -> None:
    """Discard a program's instrument and zone marks."""
    provenance = archive.provenance
    instruments = provenance.instruments - {(bank, program)}
    archive.history.set(provenance, "instruments", instruments)
    _set_zones(archive, bank, program, ())


def forget_instruments(archive: "SoundArchive", bank: Bank) -> None:
    """Discard instrument and zone marks after replacing a bank file. Keep any mark on the bank itself."""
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
    marks = {mark for mark in provenance.zones if mark[0] is not bank or mark[1] != program}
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
