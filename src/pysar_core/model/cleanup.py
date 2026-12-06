"""Find and remove archive data that no item uses.

find_unused() identifies removable resources. remove_unused() repeats the search after each removal and records one
undoable edit. Players and groups remain because game code may use them without an archive reference.
"""

from dataclasses import dataclass, field, fields
from typing import Any

from pysar_core.errors import PysarCoreError
from pysar_core.formats import FileKind
from pysar_core.model import wave_contents
from pysar_core.model.archive import SoundArchive
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.files import Peeked, SoundFile, WaveArchive
from pysar_core.model.items import Bank, Item, SequenceSound, StreamSound, WaveSound, describe
from pysar_core.model.wave_systems import bank_systems


@dataclass(slots=True)
class Unused:
    banks: list[Bank] = field(default_factory=list)
    files: list[SoundFile] = field(default_factory=list)
    wave_archives: list[WaveArchive] = field(default_factory=list)
    wave_sound_entries: list[tuple[SoundFile, int]] = field(default_factory=list)
    waves: list[tuple[WaveArchive, int]] = field(default_factory=list)

    def __bool__(self) -> bool:
        return any(getattr(self, unused.name) for unused in fields(self))


def find_unused(archive: SoundArchive, *, contents: bool = True) -> Unused:
    """Find resources with no known users.

    Args:
        contents: Inspect waves and wave-sound entries inside files when True.
    """
    unused = Unused()

    used_banks: set[int] = set()
    for sound in archive.sounds:
        if isinstance(sound, SequenceSound):
            used_banks.update(id(bank) for bank in sound.banks if bank is not None)

    # JaiSeq can select any bank by numeric ID without a sound-level bank reference.
    if capabilities_of(archive).banks_per_sequence:
        unused.banks = [bank for bank in archive.banks if id(bank) not in used_banks]

    streams = [sound for sound in archive.sounds if isinstance(sound, StreamSound)]
    used_files = {id(sound.file) for sound in archive.sounds}
    used_files |= {id(sound.prefetch) for sound in streams}
    used_files |= {id(bank.file) for bank in archive.banks}
    used_files |= {id(sound_set.file) for sound_set in archive.sound_sets}
    used_files |= {id(bank.wave_system) for bank in archive.banks}
    # A JAudio1 bank may use systems beyond its primary wave_system reference.
    if capabilities_of(archive).wave_system_ids:
        used_files.update(id(system) for bank in archive.banks for system in bank_systems(archive, bank))
    unused.files = [file for file in archive.files if id(file) not in used_files]

    used_wave_archives = _used_wave_archives(archive)
    # Empty wave archives may belong to unavailable external groups with unknown users.
    unused.wave_archives = [
        wave_archive
        for wave_archive in archive.wave_archives
        if id(wave_archive) not in used_wave_archives and not wave_archive.is_empty
    ]

    if contents:
        peeked = Peeked()
        entries = _unused_wave_sound_entries(archive, used_files, peeked)
        unused.wave_sound_entries = entries
        unused.waves = _unused_waves(archive, used_wave_archives, peeked)

    return unused


def remove_unused(archive: SoundArchive, *, contents: bool = True, keep: Unused | None = None) -> Unused:
    """Remove unused resources until no further removal is possible.

    The complete operation is one undoable edit. Resources in keep stay, and
    so do their dependencies.
    Returned wave and entry indices refer to their positions before this operation.
    """
    removed = Unused()
    numbering = _OriginalIndices()
    with archive.history.edit("Remove unused items"):
        while unused := find_unused(archive, contents=contents):
            if keep is not None:
                unused = _apart_from(unused, keep, archive, numbering)

            if not unused:
                break

            items: list[Item] = [*unused.banks, *unused.files, *unused.wave_archives]
            for item in items:
                archive.remove(item)

            # Descending removal preserves the remaining indices during this pass.
            for file, index in sorted(unused.wave_sound_entries, key=_by_index_down):
                count = wave_contents.wave_sound_entry_count(file)
                original = numbering.remove(file, index, count)
                removed.wave_sound_entries.append((file, original))
                wave_contents.remove_wave_sound_entry(archive, file, index)

            for wave_archive, index in sorted(unused.waves, key=_by_index_down):
                count = wave_contents.wave_count(archive, wave_archive)
                original = numbering.remove(wave_archive, index, count)
                removed.waves.append((wave_archive, original))
                wave_contents.remove_wave(archive, wave_archive, index)

            removed.banks += unused.banks
            removed.files += unused.files
            removed.wave_archives += unused.wave_archives

    return removed


def unused_after_removing(archive: SoundArchive, item: Item) -> Unused:
    """Preview resources orphaned by removing item.

    The archive is restored before return. Resources already unused are excluded. InUseError follows the same rules
    as SoundArchive.remove(). Returned indices refer to the original archive.
    """
    try:
        with archive.history.edit("Preview"):
            raise _Preview(_remove_with_unused(archive, item))
    except _Preview as preview:
        return preview.removed


def remove_with_unused(archive: SoundArchive, item: Item) -> Unused:
    """Remove item and its newly orphaned resources in one undoable edit."""
    with archive.history.edit(f"Remove {describe(item)}"):
        return _remove_with_unused(archive, item)


def _remove_with_unused(archive: SoundArchive, item: Item) -> Unused:
    unused = find_unused(archive)
    archive.remove(item)
    return remove_unused(archive, keep=unused)


def remove_wave_with_unused(archive: SoundArchive, wave_archive: WaveArchive, index: int) -> None:
    """Remove a wave that no instrument or sound plays, in one undoable edit.

    A wave-sound entry that no sound plays can still name the wave. Every
    such entry is removed with the wave. A wave-sound file that no sound uses
    is removed too once the edit leaves it without an entry and its own wave
    archive without a wave.

    Raises:
        InUseError: If an instrument region names the wave, or a wave-sound
            entry that a sound plays.
    """
    with archive.history.edit("Remove wave"):
        for file, entry in _unplayed_entries_naming(archive, wave_archive, index):
            wave_contents.remove_wave_sound_entry(archive, file, entry)

        wave_contents.remove_wave(archive, wave_archive, index)
        if not wave_contents.wave_count(archive, wave_archive):
            _remove_emptied_files(archive, wave_archive)


def _unplayed_entries_naming(
    archive: SoundArchive, wave_archive: WaveArchive, index: int
) -> list[tuple[SoundFile, int]]:
    """Find the wave-sound entries that name a wave and that no sound plays.

    The entries of a file come highest first. Removing them in this order
    leaves the entry numbers still to come unchanged.
    """
    positions = wave_contents.wave_user_positions(archive, wave_archive, index)
    found: list[tuple[SoundFile, int]] = []
    for file in archive.files:
        naming = {position for user, position in positions if user is file}
        if not naming or file.kind is not FileKind.WAVE_SOUND:
            continue

        played = {sound.index for sound in archive.sounds if isinstance(sound, WaveSound) and sound.file is file}

        # A wave-sound file lists its wave references entry by entry, one for
        # each note. Counting notes turns a reference's position into its
        # entry.
        first = 0
        unplayed = []
        entries = wave_contents.wave_sound_entries_in(file, file.contents)
        for number, entry in enumerate(entries):
            notes = range(first, first + len(entry.notes))
            first = notes.stop
            if number not in played and not naming.isdisjoint(notes):
                unplayed.append(number)

        found += [(file, number) for number in reversed(unplayed)]

    return found


def _remove_emptied_files(archive: SoundArchive, wave_archive: WaveArchive) -> None:
    """Remove the unused wave-sound files that own an emptied wave archive.

    A file with an entry left stays, and so does the wave archive while a
    file still uses it. Archives that list wave archives as items of their
    own keep an empty one, since it has an ID that other files count from.
    """
    if capabilities_of(archive).wave_archive_items:
        return

    unused = {id(file) for file in find_unused(archive, contents=False).files}
    for file in archive.files_using(wave_archive):
        emptied = file.kind is FileKind.WAVE_SOUND and not wave_contents.wave_sound_entry_count(file)
        if emptied and id(file) in unused:
            archive.remove(file)

    if not archive.files_using(wave_archive):
        archive.remove(wave_archive)


class _Preview(Exception):
    def __init__(self, removed: Unused) -> None:
        self.removed = removed


def _apart_from(unused: Unused, keep: Unused, archive: SoundArchive, numbering: "_OriginalIndices") -> Unused:
    kept = _keys(keep)
    rest = Unused()
    rest.banks = [bank for bank in unused.banks if id(bank) not in kept["banks"]]
    rest.files = [file for file in unused.files if id(file) not in kept["files"]]
    rest.wave_archives = [
        wave_archive for wave_archive in unused.wave_archives if id(wave_archive) not in kept["wave_archives"]
    ]

    for file, index in unused.wave_sound_entries:
        count = wave_contents.wave_sound_entry_count(file)
        original = numbering.original(file, index, count)
        if (id(file), original) not in kept["wave_sound_entries"]:
            rest.wave_sound_entries.append((file, index))

    for wave_archive, index in unused.waves:
        count = wave_contents.wave_count(archive, wave_archive)
        original = numbering.original(wave_archive, index, count)
        if (id(wave_archive), original) not in kept["waves"]:
            rest.waves.append((wave_archive, index))

    return rest


def _lists(unused: Unused) -> dict[str, list[Any]]:
    return {kind.name: getattr(unused, kind.name) for kind in fields(Unused)}


def _keys(unused: Unused) -> dict[str, set[object]]:
    return {kind: {_key(entry) for entry in entries} for kind, entries in _lists(unused).items()}


def _key(entry: object) -> object:
    if isinstance(entry, tuple):
        owner, index = entry
        return id(owner), index

    return id(entry)


def _by_index_down(entry: tuple[object, int]) -> int:
    return -entry[1]


class _OriginalIndices:
    def __init__(self) -> None:
        self._lists: dict[int, tuple[object, list[int]]] = {}

    def original(self, owner: object, index: int, count: int) -> int:
        return self._indices(owner, count)[index]

    def remove(self, owner: object, index: int, count: int) -> int:
        return self._indices(owner, count).pop(index)

    def _indices(self, owner: object, count: int) -> list[int]:
        # Retain owners so Python cannot reuse their IDs during removal.
        _, indices = self._lists.setdefault(id(owner), (owner, list(range(count))))
        return indices


def _used_wave_archives(archive: SoundArchive) -> set[int]:
    used = {id(file.wave_archive) for file in archive.files}
    used |= {id(entry.copy.wave_archive) for entry in archive.group_items() if isinstance(entry.copy, SoundFile)}
    for bank in archive.banks:
        used.update(id(wave_archive) for wave_archive in bank.wave_archives)

    for sound_set in archive.sound_sets:
        used.update(id(wave_archive) for wave_archive in sound_set.wave_archives)

    used.update(map(id, archive.named_wave_archives()))
    return used


def _unused_wave_sound_entries(
    archive: SoundArchive, used_files: set[int], peeked: Peeked
) -> list[tuple[SoundFile, int]]:
    played: dict[int, set[int]] = {}
    for sound in archive.sounds:
        if isinstance(sound, WaveSound) and sound.file is not None:
            played.setdefault(id(sound.file), set()).add(sound.index)

    unused = []
    for file in archive.files:
        if id(file) not in played or id(file) not in used_files:
            continue

        if file.kind is not FileKind.WAVE_SOUND:
            continue

        try:
            contents = peeked.contents(file)
        except PysarCoreError:
            continue

        indices = range(len(wave_contents.wave_sound_entries_in(file, contents)))
        unused += [(file, i) for i in indices if i not in played[id(file)]]

    return unused


def _unused_waves(archive: SoundArchive, used_wave_archives: set[int], peeked: Peeked) -> list[tuple[WaveArchive, int]]:
    unused = []
    found = wave_contents.WaveArchiveUsers(archive)
    for wave_archive in archive.wave_archives:
        if id(wave_archive) not in used_wave_archives:
            continue

        users = found.of(wave_archive)
        # Unknown user formats may reference waves that this scan cannot identify.
        if any(file.kind not in wave_contents.WAVE_USERS for file in users):
            continue

        try:
            count, played = wave_contents.wave_usage(archive, wave_archive, peeked, found)
        except PysarCoreError:
            continue

        unused += [(wave_archive, i) for i in range(count) if i not in played]

    return unused
