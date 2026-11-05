"""Replace a Nitro bank file together with its wave archive.

All banks sharing the file move to the replacement waves in one history edit. A slot-zero archive can be reused only
when no other bank references it. Otherwise replacement creates a separate wave archive.
"""

from typing import TYPE_CHECKING

from pysar_core.model.files import SoundFile, WaveArchive
from pysar_core.model.items import Bank
from pysar_core.model.wave_archive_numbers import bank_slots

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


def replace_with_waves(archive: "SoundArchive", file: SoundFile, data: bytes, waves: bytes) -> None:
    """Replace bank and wave bytes atomically. Repoint all banks using the original file to slot zero."""
    banks = [bank for bank in archive.banks if bank.file is file]
    old_waves = _own_wave_archive(archive, banks)
    with archive.history.edit("Replace a bank and its waves"):
        archive.replace_file_data(file, data)
        if old_waves is not None:
            new_waves = old_waves
            archive.replace_file_data(new_waves, waves)
        else:
            new_waves = WaveArchive(waves)
            archive.add(new_waves)

        for bank in banks:
            archive.set(bank, wave_archives=[new_waves], wave_archive_slots=[])


def _own_wave_archive(archive: "SoundArchive", banks: list[Bank]) -> WaveArchive | None:
    in_first_slot = {id(each): each for each in map(_first_slot, banks)}
    if len(in_first_slot) != 1:
        return None

    (wave_archive,) = in_first_slot.values()
    if wave_archive is None:
        return None

    users = [user for user in archive.users(wave_archive) if isinstance(user, Bank)]
    if any(not any(user is bank for bank in banks) for user in users):
        return None

    return wave_archive


def _first_slot(bank: Bank) -> WaveArchive | None:
    for slot, wave_archive in zip(bank_slots(bank), bank.wave_archives, strict=False):
        if slot == 0:
            return wave_archive

    return None
