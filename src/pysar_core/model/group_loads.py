"""Update group load records and the files they require.

load() and unload() record one undoable edit. DS groups only record loads. Wii groups only embed files.
Newer Nintendo groups support both. DS sequence-archive sounds load through their shared sound set.
"""

from collections.abc import Sequence

from pysar_core.formats import FileKind
from pysar_core.formats.nw.grp import LoadFlag
from pysar_core.model import provenance
from pysar_core.model.archive import SoundArchive
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.edit_checks import check_references_to, contains
from pysar_core.model.files import SoundFile, WaveArchive
from pysar_core.model.items import (
    Bank,
    Group,
    GroupFile,
    GroupLoad,
    Loadable,
    SequenceSound,
    Sound,
    SoundSet,
    StreamSound,
    WaveSound,
    describe,
)
from pysar_core.model.nitro.sequences import sequence_archive_of
from pysar_core.model.wave_archive_numbers import wave_archives_named_by


def needed_files(archive: SoundArchive, item: Loadable, parts: LoadFlag = LoadFlag.ALL) -> list[GroupFile]:
    """Return distinct internal files needed for the requested load flags."""
    files: list[GroupFile] = []
    for file in _files_of(archive, item, parts):
        if file is not None and not file.is_external and not contains(files, file):
            files.append(file)

    return files


def group_files(archive: SoundArchive, group: Group) -> list[GroupFile]:
    """Return distinct files embedded in the group or required by its load records."""
    files = {id(entry.file): entry.file for entry in group.items}
    for each in group.loads:
        if each.item is not None:
            for file in needed_files(archive, each.item, each.parts):
                files.setdefault(id(file), file)

    return list(files.values())


def load(archive: SoundArchive, group: Group, item: Loadable, parts: LoadFlag = LoadFlag.ALL) -> None:
    """Add an item to a group in one undoable edit.

    Repeated requests combine flags. The group and item must belong to the archive.
    """
    check_references_to(archive, group)
    check_references_to(archive, item)
    item = _loaded(archive, item)
    stored = needed_files(archive, item, parts) if _stores_files(archive) else []
    with archive.history.edit(f"Let {describe(group)} load {describe(item)}"):
        for file in stored:
            if not any(entry.file is file for entry in group.items):
                archive.add_to_group(group, file)

        stores_loads = capabilities_of(archive).stores(Group, "loads")
        if stores_loads:
            existing = next((each for each in group.loads if each.item is item), None)
            if existing is None:
                added = GroupLoad(item, parts)
                archive.history.append(group.loads, added)
                provenance.mark(archive, added)
            else:
                archive.history.set(existing, "parts", existing.parts | parts)


def unload(archive: SoundArchive, group: Group, item: Loadable) -> None:
    """Remove the load record and files no other loaded item requires."""
    check_references_to(archive, group)
    check_references_to(archive, item)
    item = _loaded(archive, item)
    kept = _needed_by_others(archive, group, item)
    with archive.history.edit(f"Let {describe(group)} not load {describe(item)}"):
        for each in [each for each in group.loads if each.item is item]:
            archive.history.remove(group.loads, each)

        needed = needed_files(archive, item) if _stores_files(archive) else []
        for file in needed:
            stored = any(entry.file is file for entry in group.items)
            if stored and not contains(kept, file):
                archive.remove_from_group(group, file)


def new_group(
    archive: SoundArchive,
    name: str | None,
    loads: Sequence[Loadable | tuple[Loadable, LoadFlag]] = (),
    index: int | None = None,
) -> Group:
    """Create a group and populate its loads in one undoable edit."""
    group = Group(name)
    with archive.history.edit(f"Add {describe(group)}"):
        archive.add(group, index)
        for each in loads:
            item, parts = each if isinstance(each, tuple) else (each, LoadFlag.ALL)
            load(archive, group, item, parts)

    return group


def loaded_items(archive: SoundArchive, group: Group) -> list[Loadable]:
    """Return explicit loads or infer items from embedded files.

    An inferred bank load is omitted when an inferred sound already uses that bank.
    """
    if group.loads:
        return [load.item for load in group.loads if load.item is not None]

    stored = {id(entry.file) for entry in group.items}
    sounds = [sound for sound in archive.sounds if id(sound.file) in stored]
    played = {id(bank) for sound in sounds if isinstance(sound, SequenceSound) for bank in sound.banks}
    banks = [bank for bank in archive.banks if id(bank.file) in stored and id(bank) not in played]
    return [*sounds, *banks]


def _needed_by_others(archive: SoundArchive, group: Group, item: Loadable) -> list[GroupFile]:
    parts: dict[int, LoadFlag] = {}
    for load in group.loads:
        key = id(load.item)
        parts[key] = parts.get(key, LoadFlag(0)) | load.parts
    needed: list[GroupFile] = []
    for other in loaded_items(archive, group):
        if other is not item:
            needed += needed_files(archive, other, parts.get(id(other), LoadFlag.ALL))

    return needed


def _files_of(archive: SoundArchive, item: Loadable, parts: LoadFlag) -> list[GroupFile | None]:
    if isinstance(item, SoundSet):
        return _set_files(archive, item, parts)

    if isinstance(item, WaveArchive):
        return [item] if parts & LoadFlag.WARC and _stores_waves(archive) else []

    if isinstance(item, Bank):
        return _bank_files(archive, item, parts)

    return _sound_files(archive, item, parts)


def _sound_files(archive: SoundArchive, sound: Sound, parts: LoadFlag) -> list[GroupFile | None]:
    if isinstance(sound, StreamSound):
        return [sound.prefetch]

    if isinstance(sound, WaveSound):
        own = [sound.file] if parts & LoadFlag.WSD else []
        return own + _played_from(archive, sound.file, parts)

    files: list[GroupFile | None] = []
    if isinstance(sound, SequenceSound):
        files += [sound.file] if parts & LoadFlag.SEQ else []
        for bank in sound.banks:
            files += [] if bank is None else _bank_files(archive, bank, parts)

    return files


def _bank_files(archive: SoundArchive, bank: Bank, parts: LoadFlag) -> list[GroupFile | None]:
    own: list[GroupFile | None] = [bank.file] if parts & LoadFlag.BANK else []
    played = _played_from(archive, bank.file, parts)
    if parts & LoadFlag.WARC and _stores_waves(archive):
        played += bank.wave_archives

    return own + played


def _set_files(archive: SoundArchive, sound_set: SoundSet, parts: LoadFlag) -> list[GroupFile | None]:
    files: list[GroupFile | None] = []
    for sound in sound_set.sounds:
        files += _sound_files(archive, sound, parts)

    file = sound_set.file
    if file is not None:
        flag = LoadFlag.SEQ if file.kind is FileKind.SEQUENCE_ARCHIVE else LoadFlag.WSD
        if parts & flag:
            files.append(file)

    if parts & LoadFlag.WARC and _stores_waves(archive):
        files += sound_set.wave_archives

    return files


def _played_from(archive: SoundArchive, file: SoundFile | None, parts: LoadFlag) -> list[GroupFile | None]:
    if file is None or not parts & LoadFlag.WARC or not _stores_waves(archive):
        return []

    numbers = sorted(wave_archives_named_by(file))
    wave_archives = archive.wave_archives
    return [wave_archives[number] for number in numbers if number < len(wave_archives)]


def _loaded(archive: SoundArchive, item: Loadable) -> Loadable:
    if isinstance(item, Sound):
        return sequence_archive_of(archive, item) or item

    return item


def _stores_files(archive: SoundArchive) -> bool:
    return capabilities_of(archive).stores(Group, "items")


def _stores_waves(archive: SoundArchive) -> bool:
    return capabilities_of(archive).wave_archive_items
