"""Translate JAudio2 provenance into appended archive marks.

Trailer indices follow the serialized item order. Saving supplies that order because edits can reorder model lists.
Marks for resources absent from the output are omitted.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pysar_core.errors import PysarCoreError, WriteError
from pysar_core.formats import pysar_trailer
from pysar_core.formats.jaudio import ibnk, ibnk0
from pysar_core.formats.pysar_trailer import Kind, Status, Trailer
from pysar_core.model.files import SoundFile, StoredFile, WaveArchive
from pysar_core.model.items import Bank, Player, Sound
from pysar_core.model.jaudio2.layout import layout_of
from pysar_core.model.provenance import Provenance
from pysar_core.model.wave_systems import records_of

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

LONGEST = pysar_trailer.HEADER.size + pysar_trailer.MAX_SIZE + 4


@dataclass(frozen=True, slots=True)
class StoredItems:
    """Keep model identities in the order used when reopening the saved archive."""

    sounds: Sequence[Sound]
    banks: Sequence[Bank]
    players: Sequence[Player]
    files: Sequence[StoredFile]
    wave_archives: Sequence[WaveArchive | None]

    def tables(self) -> dict[Kind, Sequence[object]]:
        return {
            Kind.SOUND: self.sounds,
            Kind.BANK: self.banks,
            Kind.PLAYER: self.players,
            Kind.FILE: self.files,
            Kind.WAVE_ARCHIVE: self.wave_archives,
        }


def split(data: bytes | memoryview) -> tuple[memoryview, Trailer]:
    view = memoryview(data)
    tail = bytes(view[-LONGEST:])
    start = len(tail)
    while (start := tail.rfind(pysar_trailer.MAGIC, 0, start)) >= 0:
        trailer = pysar_trailer.read(tail[start:])
        if trailer.status is Status.VALID:
            return view[: len(view) - len(tail) + start], trailer

    return view, Trailer(status=Status.NONE)


def provenance_of(archive: "SoundArchive", trailer: Trailer) -> Provenance:
    marks = trailer.marks
    items: set[object] = set()
    for kind, table in _tables(archive).items():
        items |= {table[number] for (number,) in marks.get(kind, ()) if number < len(table)}

    banks, files = archive.banks, archive.files
    instruments = {
        (banks[bank], program)
        for bank, program in marks.get(Kind.INSTRUMENT, ())
        if bank < len(banks) and _has_program(banks[bank], program)
    }
    zones = {
        (banks[bank], program, zone)
        for bank, program, zone in marks.get(Kind.ZONE, ())
        if bank < len(banks) and _has_program(banks[bank], program)
    }
    waves = {
        (files[file], wave)
        for file, wave in marks.get(Kind.WAVE, ())
        if file < len(files) and wave < _wave_count(archive, files[file])
    }
    return Provenance(
        frozenset(items),
        instruments=frozenset(instruments),
        zones=frozenset(zones),
        waves=frozenset(waves),
        trailer=trailer.status,
    )


def marks_of(archive: "SoundArchive", *, order: StoredItems | None = None) -> dict[Kind, set[tuple[int, ...]]]:
    """Map provenance to serialized item indices.

    Raises:
        WriteError: If changed sequence references need an unloaded companion to preserve pending file marks.
    """
    provenance = archive.provenance
    marks: dict[Kind, set[tuple[int, ...]]] = {}
    if order is None:
        order = StoredItems(archive.sounds, archive.banks, archive.players, archive.files, archive.wave_archives)
    tables = order.tables()
    stored_files = order.files
    added = {id(item) for item in provenance.items}
    for kind, table in tables.items():
        marks[kind] = {(number,) for number, item in enumerate(table) if id(item) in added}

    layout = layout_of(archive)
    if layout is not None and layout.pending_file_marks:
        referenced = {sound.file for sound in order.sounds if sound.file in layout.sequence_ids}
        if referenced != set(layout.sequence_ids):
            raise WriteError(
                f"cannot preserve sequence provenance without companion {layout.sequence_archive!r}. "
                "Load it before changing sequence references"
            )
        marks[Kind.FILE].update((len(stored_files) + index,) for index in layout.pending_file_marks)

    banks = {id(bank): number for number, bank in enumerate(order.banks)}
    file_numbers: dict[int, list[int]] = {}
    for number, file in enumerate(stored_files):
        file_numbers.setdefault(id(file), []).append(number)
    marks[Kind.INSTRUMENT] = {
        (banks[id(bank)], program)
        for bank, program in provenance.instruments
        if id(bank) in banks and _has_program(bank, program)
    }
    marks[Kind.ZONE] = {
        (banks[id(bank)], program, zone)
        for bank, program, zone in provenance.zones
        if id(bank) in banks and _has_program(bank, program)
    }
    marks[Kind.WAVE] = {
        (number, wave)
        for file, wave in provenance.waves
        if wave < _wave_count(archive, file)
        for number in file_numbers.get(id(file), ())
    }
    return marks


def trailer_of(archive: "SoundArchive", *, order: StoredItems | None = None) -> bytes:
    """Encode marks in serialized order. Omitted order uses the current model lists."""
    return pysar_trailer.write(marks_of(archive, order=order))


def _tables(archive: "SoundArchive") -> dict[Kind, Sequence[object]]:
    return {
        Kind.SOUND: archive.sounds,
        Kind.BANK: archive.banks,
        Kind.PLAYER: archive.players,
        Kind.FILE: archive.files,
        Kind.WAVE_ARCHIVE: archive.wave_archives,
    }


def _has_program(bank: Bank, program: int) -> bool:
    contents = _contents(bank.file)
    if not isinstance(contents, (ibnk.Ibnk, ibnk0.Ibnk0)):
        return False

    programs = contents.programs
    return 0 <= program < len(programs) and programs[program] is not None


def _wave_count(archive: "SoundArchive", file: SoundFile) -> int:
    counts = [
        len(records_of(archive, wave_archive))
        for bank in archive.banks
        if bank.file is file
        for wave_archive in bank.wave_archives
    ]
    return max(counts, default=0)


def _contents(file: StoredFile | None) -> object:
    if file is None or file.is_empty:
        return None

    try:
        return file.peek_contents()
    except PysarCoreError:
        return None
