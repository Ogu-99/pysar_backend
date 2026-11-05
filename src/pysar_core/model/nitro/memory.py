"""Estimate Nitro file and group heap growth after editing.

memory_growth() compares the rebuilt archive with its opening baseline. Group estimates deduplicate shared files and
include the heap allocator's block overhead. group_memory() also reports allocations that did not grow.

These sizes do not reveal the game's heap capacity. Stream audio is read incrementally without allocating the complete
file in the sound heap.
"""

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pysar_core.binary import align_up
from pysar_core.formats.nitro import sdat
from pysar_core.formats.nitro.sdat import Sdat
from pysar_core.formats.nw.grp import LoadFlag
from pysar_core.model.files import StoredFile, WaveArchive
from pysar_core.model.items import Bank, Group, GroupLoad, SequenceSound, Sound, SoundSet
from pysar_core.model.nitro.layout import Layout, layout_of
from pysar_core.model.nitro.saving import Saved, saved
from pysar_core.model.nitro.sequences import archive_file

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


# NNS_SndHeapAlloc in Mario & Sonic at the Olympic Winter Games uses these alignment and header sizes.
HEAP_ALIGNMENT = 0x20
HEAP_BLOCK_HEADER = 0x20


@dataclass(frozen=True, slots=True)
class GrownFile:
    """A file whose rounded heap allocation increased.

    Attributes:
        sounds: Includes indirect users through banks and wave archives.
        loaded_size: Original file bytes before allocator overhead.
        size: Current file bytes before allocator overhead.
    """

    file: StoredFile | SoundSet
    items: tuple[object, ...]

    sounds: tuple[Sound, ...]
    loaded_size: int
    size: int


@dataclass(frozen=True, slots=True)
class GrownGroup:
    group: Group
    loaded_size: int
    size: int


@dataclass(frozen=True, slots=True)
class GroupMemory:
    """Heap bytes required by one group. loaded_size is None for a newly added group."""

    group: Group
    loaded_size: int | None
    size: int


@dataclass(frozen=True, slots=True)
class MemoryGrowth:
    """Changes that increase rounded heap allocations.

    Attributes:
        tables: Original and current INFO/FAT byte totals. None means their rounded allocations did not grow.
    """

    files: tuple[GrownFile, ...] = ()
    groups: tuple[GrownGroup, ...] = ()

    tables: tuple[int, int] | None = None


def record_loaded(archive: "SoundArchive", layout: Layout, loaded: Sdat, entries: Iterable[tuple[object, int]]) -> None:
    """Record file sizes and group allocations as the fixed baseline for later edits."""
    for item, file_id in entries:
        layout.loaded_sizes[item] = fat_size(len(loaded.files[file_id]), layout)

    layout.loaded_tables = sdat.table_sizes(loaded)
    sizes = {id(key): size for item, size in layout.loaded_sizes.items() if (key := _file_key(item)) is not None}
    layout.loaded_groups = {group: _group_size(group, sizes) for group in archive.groups}


def memory_growth(archive: "SoundArchive") -> MemoryGrowth:
    """Report increased allocations relative to the archive's opening state."""
    layout = layout_of(archive)
    if layout.loaded_tables is None:
        return MemoryGrowth()

    stored = saved(archive)
    sizes = _stored_sizes(stored, layout)
    numbered = stored.tables.numbers
    groups = [
        GrownGroup(each.group, each.loaded_size, each.size)
        for each in _group_memory(archive, layout, sizes)
        if each.loaded_size is not None and each.size > each.loaded_size
    ]
    tables = sdat.table_sizes(stored.sdat)
    grown_tables = None
    if _in_memory(*tables) > _in_memory(*layout.loaded_tables):
        grown_tables = (sum(layout.loaded_tables), sum(tables))

    present = [item for item in layout.loaded_sizes if id(item) in numbered]
    files = _grown_files(archive, layout, present, sizes)
    files.sort(key=lambda grown: stored.file_ids[id(grown.file)])
    return MemoryGrowth(tuple(files), tuple(groups), grown_tables)


def group_memory(archive: "SoundArchive") -> tuple[GroupMemory, ...]:
    """Report current group allocations beside their original heap sizes in bytes."""
    layout = layout_of(archive)
    sizes = _stored_sizes(saved(archive), layout)
    return tuple(_group_memory(archive, layout, sizes))


def fat_size(size: int, layout: Layout) -> int:
    """Apply the loaded FAT convention for including file-alignment padding in sizes."""
    return align_up(size, layout.file_alignment) if layout.padded_sizes else size


def _stored_sizes(stored: Saved, layout: Layout) -> dict[int, int]:
    return {key: fat_size(len(stored.sdat.files[file_id]), layout) for key, file_id in stored.file_ids.items()}


def _group_memory(archive: "SoundArchive", layout: Layout, sizes: Mapping[int, int]) -> Iterator[GroupMemory]:
    for group in archive.groups:
        loaded = layout.loaded_groups.get(group)
        yield GroupMemory(group, loaded, _group_size(group, sizes))


def _grown_files(
    archive: "SoundArchive", layout: Layout, items: list[object], sizes: Mapping[int, int]
) -> list[GrownFile]:
    files: dict[int, StoredFile | SoundSet] = {}
    users: dict[int, list[object]] = {}
    loaded_sizes: dict[int, int] = {}
    for item in items:
        key = _file_key(item)
        if key is None or id(key) not in sizes:
            continue

        loaded = layout.loaded_sizes[item]
        if _in_memory(sizes[id(key)]) <= _in_memory(loaded):
            continue

        files[id(key)] = key
        users.setdefault(id(key), []).append(item)
        loaded_sizes[id(key)] = max(loaded, loaded_sizes.get(id(key), 0))

    sounds = _sounds_by_file(archive)
    return [
        GrownFile(file, tuple(users[key]), tuple(sounds.get(key, [])), loaded_sizes[key], sizes[key])
        for key, file in files.items()
    ]


def _sounds_by_file(archive: "SoundArchive") -> dict[int, list[Sound]]:
    sounds: dict[int, dict[int, Sound]] = {}
    for sound in archive.sounds:
        if not isinstance(sound, SequenceSound):
            continue

        keys: list[object | None] = [sound.file]
        for bank in sound.banks:
            if bank is not None:
                keys += [bank.file, *bank.wave_archives]

        for key in keys:
            if key is not None:
                sounds.setdefault(id(key), {})[id(sound)] = sound

    return {key: list(users.values()) for key, users in sounds.items()}


def _file_key(item: object) -> StoredFile | SoundSet | None:
    if isinstance(item, SequenceSound | Bank):
        return item.file

    if isinstance(item, SoundSet):
        return archive_file(item) or item

    if isinstance(item, WaveArchive):
        return item

    return None


def _group_size(group: Group, sizes: Mapping[int, int]) -> int:
    keys = set()
    for load in group.loads:
        for item in _loaded_items(load):
            key = _file_key(item)
            if key is not None and id(key) in sizes:
                keys.add(id(key))

    return sum(_in_memory(sizes[key]) for key in keys)


def _loaded_items(load: GroupLoad) -> list[object]:
    item, parts = load.item, load.parts
    loaded: list[object] = []
    banks: list[Bank] = []
    if isinstance(item, SequenceSound):
        banks = [bank for bank in item.banks if bank is not None]
        if parts & LoadFlag.SEQ:
            loaded.append(item)
    elif isinstance(item, SoundSet):
        if parts & LoadFlag.SEQ:
            loaded.append(item)
    elif isinstance(item, Bank):
        banks = [item]
    elif isinstance(item, WaveArchive) and parts & LoadFlag.WARC:
        loaded.append(item)

    if parts & LoadFlag.BANK:
        loaded += banks

    if parts & LoadFlag.WARC:
        loaded += [each for bank in banks for each in bank.wave_archives]

    return loaded


def _in_memory(*sizes: int) -> int:
    return sum(HEAP_BLOCK_HEADER + align_up(size, HEAP_ALIGNMENT) for size in sizes)
