"""Resolve archive sound and bank selectors.

Selectors accept item objects or names. Sound selectors also accept a zero-based index in the archive sound list.
Queries report missing or foreign items before playback accesses their resources.
"""

from typing import TYPE_CHECKING

from pysar_core.errors import ArgumentError, NotFoundError
from pysar_core.model.items import Bank, Sound, describe

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


SoundSelector = Sound | str | int


def find_sound(archive: "SoundArchive", sound: SoundSelector | None) -> Sound:
    """Resolve an archive sound by object or name or zero-based list index."""
    if sound is None:
        raise ArgumentError("sound selector is required")

    if isinstance(sound, Sound):
        if not any(item is sound for item in archive.sounds):
            raise NotFoundError(f"cannot select {describe(sound)} from another archive")
        return sound

    if isinstance(sound, str):
        found = archive.sound(sound)
    else:
        found = archive.sounds[sound] if 0 <= sound < len(archive.sounds) else None

    if found is None:
        raise NotFoundError(f"archive has no sound {sound!r}")

    return found


def find_sound_or_bank(archive: "SoundArchive", item: SoundSelector | Bank | None) -> Sound | Bank:
    """Resolve a sound or bank. Sounds take precedence when both use the same name."""
    if isinstance(item, Bank):
        return find_bank(archive, item)

    if isinstance(item, str) and archive.sound(item) is None:
        bank = archive.bank(item)
        if bank is None:
            raise NotFoundError(f"archive has no sound or bank {item!r}")

        return bank

    return find_sound(archive, item)


def find_bank(archive: "SoundArchive", bank: Bank | str) -> Bank:
    """Resolve a bank by object or name."""
    if isinstance(bank, Bank):
        if not any(item is bank for item in archive.banks):
            raise NotFoundError(f"cannot select {describe(bank)} from another archive")
        return bank

    found = archive.bank(bank)
    if found is None:
        raise NotFoundError(f"archive has no bank {bank!r}")

    return found
