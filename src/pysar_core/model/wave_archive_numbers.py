"""Resolve and update numeric wave archive references.

renumber() adjusts references after the archive's wave list changes. Nintendo DS banks use local slots instead.
The lookup functions inspect files without retaining a parse. Unreadable or unsupported files yield no references.
"""

import weakref
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from pysar_core.errors import PysarCoreError
from pysar_core.formats.nitro import sbnk
from pysar_core.formats.nw import bnk, wsd
from pysar_core.formats.nw.common import ItemType, make_item_id
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.files import SoundFile, WaveArchive
from pysar_core.model.history import History
from pysar_core.model.items import Bank
from pysar_core.sounds.nw import wave_archive_index, wave_archives_named, wave_ids_in

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

_named = weakref.WeakKeyDictionary[object, frozenset[int]]()


def wave_archives_named_by(file: SoundFile, read: Callable[[], object] | None = None) -> frozenset[int]:
    """Return the numbers of the wave archives a bank or wave-sound file names.

    The numbers are kept while the file's bytes stay the same. A file that
    can't be read names none.

    Args:
        read: Returns the file's parsed contents when the numbers aren't known
            yet. Pass it when a parse can be shared with other work. Without
            it the file is parsed here and the parse dropped.
    """
    if file.is_external or file.is_empty:
        return frozenset()

    snapshot = None if file.is_loaded else file.snapshot()
    named = _named.get(snapshot) if snapshot is not None else None
    if named is None:
        try:
            contents = file.peek_contents() if read is None or file.is_loaded else read()
            named = frozenset(wave_archives_named(contents))
        except PysarCoreError:
            named = frozenset()

        if snapshot is not None:
            _named[snapshot] = named

    return named


def named_indices(archive: "SoundArchive") -> set[int]:
    if not capabilities_of(archive).wave_archive_items:
        return set()

    files = archive.files_and_copies()
    return set().union(*(wave_archives_named_by(file) for file in files))


def renumber(archive: "SoundArchive", new_indices: Mapping[int, int]) -> None:
    if not new_indices or not capabilities_of(archive).wave_archive_items:
        return

    # Copies may share the same WaveId object. Renumbering it twice could apply the mapping to an already changed ID.
    renumbered: set[int] = set()
    for file in archive.files_and_copies():
        if not new_indices.keys() & wave_archives_named_by(file):
            continue

        contents = file.contents
        relayout_wave_ids(archive.history, contents)
        for wave_id in wave_ids_in(contents):
            index = wave_archive_index(wave_id)
            new_index = None if index is None else new_indices.get(index)
            if new_index is not None and id(wave_id) not in renumbered:
                renumbered.add(id(wave_id))
                item_id = make_item_id(ItemType.WAVE_ARCHIVE, new_index)
                archive.history.set(wave_id, "wave_archive_id", item_id)


def relayout_wave_ids(history: History, contents: object) -> None:
    if isinstance(contents, bnk.Bank | wsd.WaveSoundSet):
        history.set(contents.layout, "wave_ids", [])
    elif isinstance(contents, sbnk.Sbnk):
        history.set(contents, "unplayed_waves", [])


def bank_slots(bank: Bank) -> list[int]:
    return bank.wave_archive_slots or list(range(len(bank.wave_archives)))


def slot_files(archive: "SoundArchive", wave_archive: WaveArchive) -> list[SoundFile]:
    capabilities = capabilities_of(archive)
    if not (capabilities.bank_wave_archive_slots or capabilities.wave_systems):
        return []

    files: dict[int, SoundFile] = {}
    for bank in archive.banks:
        if bank.file is not None and any(each is wave_archive for each in bank.wave_archives):
            files.setdefault(id(bank.file), bank.file)

    return list(files.values())


def slots_of(archive: "SoundArchive", file: SoundFile, wave_archive: WaveArchive) -> frozenset[int]:
    slots: set[int] = set()
    for bank in archive.banks:
        if bank.file is file:
            pairs = zip(bank_slots(bank), bank.wave_archives, strict=True)
            slots.update(slot for slot, each in pairs if each is wave_archive)

    return frozenset(slots)
