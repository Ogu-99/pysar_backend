"""Keep bank and sound-set wave archive lists in sync with edited files.

follow() updates explicit lists after a file's sample references change. slot_for() assigns Nintendo DS bank slots.
These functions record changes through SoundArchive so undo restores both the file and its references.
"""

from typing import TYPE_CHECKING

from pysar_core.errors import EditError
from pysar_core.formats.nitro.sbnk import WAVE_ARC_SLOTS
from pysar_core.model.files import SoundFile, WaveArchive
from pysar_core.model.items import Bank, SoundSet, WaveSound, describe
from pysar_core.model.wave_archive_numbers import bank_slots, wave_archives_named_by

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

WaveArchiveItem = Bank | SoundSet


def follow(archive: "SoundArchive", file: SoundFile, named: frozenset[int]) -> None:
    """Reconcile wave archive lists after an edit. named contains the file's previous references."""
    current_indices = wave_archives_named_by(file)
    if current_indices == named:
        return

    numbers = {id(each): number for number, each in enumerate(archive.wave_archives)}
    for item in _items_listing_file(archive, file):
        others = [other for other in _files_of(item) if other is not file]
        still_named = set().union(*(wave_archives_named_by(each) for each in others))
        listed = {numbers[id(each)] for each in item.wave_archives}
        new_list = (listed - (named - current_indices - still_named)) | current_indices
        if new_list != listed:
            wave_archives = [archive.wave_archives[number] for number in sorted(new_list)]
            archive.set(item, wave_archives=wave_archives)


def _items_listing_file(archive: "SoundArchive", file: SoundFile) -> list[WaveArchiveItem]:
    items: list[WaveArchiveItem] = [*archive.banks, *archive.sound_sets]
    return [item for item in items if item.wave_archives and any(each is file for each in _files_of(item))]


def _files_of(item: WaveArchiveItem) -> list[SoundFile]:
    if isinstance(item, Bank):
        return [] if item.file is None else [item.file]

    files = [sound.file for sound in item.sounds if isinstance(sound, WaveSound) and sound.file is not None]
    if item.file is not None:
        files.append(item.file)

    return files


def slot_for(archive: "SoundArchive", bank: Bank, wave_archive: WaveArchive) -> int:
    """Reuse an assigned DS bank slot or record a new one.

    Raises:
        EditError: If all four slots are occupied.
    """
    slots = bank_slots(bank)
    pairs = list(zip(slots, bank.wave_archives, strict=True))
    for slot, each in pairs:
        if each is wave_archive:
            return slot

    free = next((slot for slot in range(WAVE_ARC_SLOTS) if slot not in slots), None)
    if free is None:
        raise EditError(
            f"cannot add {describe(wave_archive)} to {describe(bank)}: "
            f"all {WAVE_ARC_SLOTS} wave archive slots are occupied ({slots!r})"
        )

    pairs = sorted([*pairs, (free, wave_archive)], key=lambda pair: pair[0])
    new_slots = [slot for slot, _ in pairs]
    in_order = new_slots == list(range(len(new_slots)))
    archive.set(bank, wave_archives=[each for _, each in pairs], wave_archive_slots=[] if in_order else new_slots)
    return free
