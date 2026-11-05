"""Build or reuse the FILE block of a Wii archive.

Each group stores its files before its wave data. Shared waves occupy one span within a group. reuse_layout() keeps
the original block only while the loaded references and file snapshots still match.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NamedTuple

from pysar_core.binary import BinaryWriter, Parts
from pysar_core.errors import WriteError
from pysar_core.formats.nw4r.file_layout import BLOCK_HEADER_SIZE
from pysar_core.formats.nw4r.rsar import FILE_ALIGNMENT, FILE_PADDING, GroupInfo
from pysar_core.model.files import Serialized, SoundFile, WaveArchive
from pysar_core.model.items import Group, GroupItem, describe
from pysar_core.model.nw4r.layout import Source, hidden_group

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


BlockData = bytes | bytearray | memoryview | Parts


class Location(NamedTuple):
    """A byte offset and length relative to a containing block or group."""

    offset: int
    size: int


class _ItemLayout(NamedTuple):
    offset: int
    size: int
    wave_data_offset: int
    wave_data_size: int


@dataclass(slots=True)
class GroupLayout:
    """Group spans relative to FILE with individual item spans relative to their group."""

    offset: int
    size: int
    wave_data_offset: int
    wave_data_size: int
    items: list[_ItemLayout]


def wave_archive_of(entry: GroupItem) -> WaveArchive | None:
    """Resolve the wave data belonging to a group storage entry.

    Raises:
        WriteError: If the entry directly stores a wave archive instead of a Wii sound file.
    """
    stored = entry.copy_or_file
    if isinstance(stored, WaveArchive):
        raise WriteError(f"expected a sound file in Wii group, got {describe(stored)}")

    return stored.wave_archive


def build_layout(groups: list[Group], serialized: Serialized) -> tuple[Parts, list[GroupLayout]]:
    """Return FILE body parts and offsets. Shared waves are stored once per group."""
    block = _FileBlock()
    layouts = []
    for group in groups:
        group_offset = block.position
        files = []
        for entry in group.items:
            data = serialized.data(entry.copy_or_file)
            offset = block.add(data) - group_offset if data else 0
            files.append(Location(offset, len(data)))

        # NSMB Wii shares one wave-data span between files in the same group.
        wave_data_offset = block.position
        written: dict[int, Location] = {}
        items = []
        for entry, location in zip(group.items, files, strict=True):
            wave_archive = wave_archive_of(entry)
            waves = Location(0, 0)
            if wave_archive is not None:
                if id(wave_archive) not in written:
                    data = serialized.data(wave_archive)
                    offset = block.add(data) - wave_data_offset
                    written[id(wave_archive)] = Location(offset, len(data))

                waves = written[id(wave_archive)]

            items.append(_ItemLayout(*location, *waves))

        layout = GroupLayout(
            offset=group_offset,
            size=wave_data_offset - group_offset,
            wave_data_offset=wave_data_offset,
            wave_data_size=block.position - wave_data_offset,
            items=items,
        )
        layouts.append(layout)

    return block.data.parts(), layouts


class _FileBlock:
    def __init__(self) -> None:
        self.data = BinaryWriter()
        self.data.zeros(FILE_PADDING)

    @property
    def position(self) -> int:
        # FILE offsets include the header that this body buffer omits.
        return BLOCK_HEADER_SIZE + self.data.pos

    def add(self, data: bytes | memoryview) -> int:
        start = self.position
        self.data.attach(data)
        self.data.align(FILE_ALIGNMENT, -BLOCK_HEADER_SIZE)
        return start


def reuse_layout(
    archive: "SoundArchive", source: Source, hidden: list[SoundFile], serialized: Serialized
) -> tuple[BlockData, list[GroupLayout]] | None:
    """Return the original FILE body and offsets if all stored identities and data still match.

    Returns:
        None if the group structure or any file contents require a rebuilt layout.
    """
    if source.hidden is None or len(archive.groups) != len(source.groups):
        return None

    if not same_objects(hidden, [file for file, _ in source.hidden]):
        return None

    if any(file.wave_archive is not waves for file, waves in source.hidden):
        return None

    for group, loaded in zip(archive.groups, source.groups, strict=True):
        if group is not loaded.group or len(group.items) != len(loaded.items):
            return None

        for entry, (file, copy, waves) in zip(group.items, loaded.items, strict=True):
            if entry.file is not file or entry.copy is not copy:
                return None

            if wave_archive_of(entry) is not waves:
                return None

    if not _files_unchanged(source, serialized):
        return None

    loaded_groups = source.rsar.groups[: len(archive.groups) + 1]
    layouts = [_loaded_layout(group) for group in loaded_groups]
    return source.rsar.file_data, layouts


def _files_unchanged(source: Source, serialized: Serialized) -> bool:
    return all(stored.matches_snapshot(snapshot, serialized) for stored, snapshot in source.snapshots.values())


def unchanged_since_loading(archive: "SoundArchive", source: Source, serialized: Serialized) -> bool:
    """Check item numbering and file layout before retaining an opaque trailer."""
    for items, loaded in zip(item_lists(archive), source.item_lists, strict=True):
        if not same_objects(items, loaded):
            return False

    return reuse_layout(archive, source, hidden_group(archive), serialized) is not None


def item_lists(archive: "SoundArchive") -> list[list[object]]:
    return [list(archive.sounds), list(archive.banks), list(archive.players), list(archive.groups), list(archive.files)]


def _loaded_layout(group: GroupInfo) -> GroupLayout:
    items = [_ItemLayout(item.offset, item.size, item.wave_data_offset, item.wave_data_size) for item in group.items]
    return GroupLayout(
        offset=group.offset,
        size=group.size,
        wave_data_offset=group.wave_data_offset,
        wave_data_size=group.wave_data_size,
        items=items,
    )


def same_objects(first: list[Any], second: list[Any]) -> bool:
    if len(first) != len(second):
        return False

    return all(a is b for a, b in zip(first, second, strict=True))
