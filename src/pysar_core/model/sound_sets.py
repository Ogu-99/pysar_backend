"""Edit contiguous sound ranges and their wave-archive references.

NintendoWare sound sets contain adjacent sounds of one kind. Nitro sets instead represent one shared sequence archive.
The editing functions validate those constraints before changing membership.
"""

from collections.abc import Sequence

from pysar_core.errors import EditError
from pysar_core.formats import FileKind
from pysar_core.formats.support import platform_support
from pysar_core.model.archive import SoundArchive
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.edit_checks import contains, index_of
from pysar_core.model.files import WaveArchive
from pysar_core.model.items import SequenceSound, Sound, SoundSet, WaveSound, describe
from pysar_core.model.wave_archive_numbers import wave_archives_named_by

WAVE_SOUND_SET_PREFIX = "WSDSET_"


def new_sound_set(
    archive: SoundArchive, name: str | None, sounds: Sequence[Sound], index: int | None = None
) -> SoundSet:
    """Add a sound set after checking its range and file references."""
    if not capabilities_of(archive).sound_sets:
        raise EditError(f"cannot add sound sets to {archive.platform.value!r} archives")

    _check_covers(archive, list(sounds))
    sound_set = SoundSet(name, list(sounds), _wave_archives_of(archive, sounds))
    archive.add(sound_set, index)
    return sound_set


def new_wave_sound_set(archive: SoundArchive, sound: WaveSound) -> SoundSet:
    """Create the single-sound set used for a new NintendoWare wave sound."""
    sound_set = SoundSet(None, [sound])
    if sound.name is not None:
        name = f"{WAVE_SOUND_SET_PREFIX}{sound.name}"
        sound_set.name = archive.free_name(sound_set, name)

    archive.add(sound_set)
    return sound_set


def add_to_set(archive: SoundArchive, sound_set: SoundSet, sound: Sound) -> None:
    """Extend a set at either end and include the new sound's wave archives."""
    index_of(archive.sound_sets, sound_set)
    if contains(sound_set.sounds, sound):
        raise EditError(f"cannot add {describe(sound)}: {describe(sound_set)} already contains it")

    covered = _in_order(archive, [*sound_set.sounds, sound])
    _check_covers(archive, covered)
    position = next(index for index, each in enumerate(covered) if each is sound)
    with archive.history.edit(f"Add {describe(sound)} to {describe(sound_set)}"):
        archive.history.insert(sound_set.sounds, position, sound)
        for wave_archive in _wave_archives_of(archive, [sound]):
            if not contains(sound_set.wave_archives, wave_archive):
                archive.history.append(sound_set.wave_archives, wave_archive)


def remove_from_set(archive: SoundArchive, sound_set: SoundSet, sound: Sound) -> None:
    """Remove an endpoint sound while retaining the set's existing wave-archive references."""
    index_of(archive.sound_sets, sound_set)
    sounds = sound_set.sounds
    if not contains(sounds, sound):
        raise EditError(f"cannot remove {describe(sound)}: {describe(sound_set)} does not contain it")

    if sound is not sounds[0] and sound is not sounds[-1]:
        raise EditError(f"cannot remove an interior sound from {describe(sound_set)}")

    with archive.history.edit(f"Remove {describe(sound)} from {describe(sound_set)}"):
        archive.history.remove(sounds, sound)


def _check_covers(archive: SoundArchive, sounds: list[Sound]) -> None:
    if not sounds:
        return

    if len({type(sound) for sound in sounds}) > 1:
        raise EditError("sound-set members must have one kind")

    support = platform_support(archive.family, archive.platform)
    archives = FileKind.SEQUENCE_ARCHIVE in support.versions
    files = {id(sound.file) for sound in sounds}
    plays_archive = all(
        isinstance(sound, SequenceSound) and sound.file is not None and sound.file.kind is FileKind.SEQUENCE_ARCHIVE
        for sound in sounds
    )
    if archives and (len(files) > 1 or not plays_archive):
        raise EditError("cannot create a DS sound set unless every sound uses the same sequence archive")

    positions = _positions(archive, sounds)
    if positions != list(range(positions[0], positions[0] + len(positions))):
        raise EditError("sound-set members must be consecutive sounds in archive order")


def _in_order(archive: SoundArchive, sounds: list[Sound]) -> list[Sound]:
    positions = _positions(archive, sounds)
    order = sorted(range(len(sounds)), key=positions.__getitem__)
    return [sounds[index] for index in order]


def _positions(archive: SoundArchive, sounds: list[Sound]) -> list[int]:
    found = {id(each): index for index, each in enumerate(archive.sounds)}
    for sound in sounds:
        if id(sound) not in found:
            raise EditError(f"cannot use {describe(sound)} from another archive")

    return [found[id(sound)] for sound in sounds]


def _wave_archives_of(archive: SoundArchive, sounds: Sequence[Sound]) -> list[WaveArchive]:
    found: list[WaveArchive] = []
    for sound in sounds:
        if not isinstance(sound, WaveSound) or sound.file is None:
            continue

        for number in sorted(wave_archives_named_by(sound.file)):
            if not 0 <= number < len(archive.wave_archives):
                raise EditError(f"cannot group {describe(sound)}: wave archive {number!r} is missing")
            wave_archive = archive.wave_archives[number]
            if not contains(found, wave_archive):
                found.append(wave_archive)

    return found
