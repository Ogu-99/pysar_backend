"""Translate NintendoWare IDs and preserve shared file ordering.

Ids captures model identities for one save operation. Loaders use the checked lookup functions to resolve stored IDs.
File order also determines IDs in external group files.
"""

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, TypeVar

from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats.nw import grp, sar
from pysar_core.formats.nw.common import INVALID_ID, ItemType, make_item_id, split_item_id
from pysar_core.model.files import SoundFile, WaveArchive
from pysar_core.model.items import (
    DEFAULT_STREAM_BUFFER_TIMES,
    Group,
    Loadable,
    SoundSet,
    StreamSound,
    WaveSound,
    describe,
)
from pysar_core.model.loaders import lookup
from pysar_core.model.nw.layout import layout_of
from pysar_core.versions import Version

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

T = TypeVar("T")


# New Super Mario Bros. U encodes empty group loads as zero rather than INVALID_ID.
EMPTY_LOAD_IDS = (INVALID_ID, 0)


def loaded_item(archive: "SoundArchive", item_id: int) -> Loadable | None:
    """Resolve a group-load ID to its model object.

    Returns:
        None for INVALID_ID.

    Raises:
        UnsupportedError: If the encoded item kind cannot be loaded by a group.
    """
    lists: dict[ItemType, Sequence[Loadable]] = {
        ItemType.SOUND: archive.sounds,
        ItemType.SOUND_GROUP: archive.sound_sets,
        ItemType.BANK: archive.banks,
        ItemType.WAVE_ARCHIVE: archive.wave_archives,
    }
    found = split_item_id(item_id)
    if found is None:
        return None

    item_type, index = found
    what = item_type.name.lower()
    items = lists.get(item_type)
    if items is None:
        raise UnsupportedError(f"unsupported group load ID {item_id!r} for {what}")

    return lookup(items, index, what)


def is_wave_sound_set(sound_set: SoundSet) -> bool:
    """Classify a set by its sounds. An empty set requires a file to represent wave sounds."""
    sounds = sound_set.sounds
    if not sounds:
        return sound_set.file is not None

    return all(isinstance(sound, WaveSound) for sound in sounds)


class Ids:
    """Assign item and file IDs for one save operation.

    The archive must remain unchanged while this mapping is used. Foreign references raise WriteError.
    """

    def __init__(self, archive: "SoundArchive") -> None:
        kinds: list[tuple[ItemType, list[Any]]] = [
            (ItemType.SOUND, archive.sounds),
            (ItemType.SOUND_GROUP, archive.sound_sets),
            (ItemType.BANK, archive.banks),
            (ItemType.PLAYER, archive.players),
            (ItemType.WAVE_ARCHIVE, archive.wave_archives),
            (ItemType.GROUP, archive.groups),
        ]
        self.items = {
            id(item): make_item_id(item_type, index) for item_type, items in kinds for index, item in enumerate(items)
        }
        self.file_table = file_table(archive)
        self.files = {id(entry): index for index, entry in enumerate(self.file_table)}

    def item(self, item: object, owner: object) -> int:
        return _find_id(self.items, item, owner)

    def optional_item(self, item: object, owner: object) -> int:
        """Return INVALID_ID for None and otherwise resolve the object identity."""
        return INVALID_ID if item is None else self.item(item, owner)

    def file(self, file: object, owner: object) -> int:
        return _find_id(self.files, file, owner)


def _find_id(ids: dict[int, int], item: object, owner: object) -> int:
    if item is None:
        raise WriteError(f"cannot save {describe(owner)}: a required reference is None")

    found = ids.get(id(item))
    if found is None:
        raise WriteError(f"cannot save {describe(owner)}: {describe(item)} is not part of the archive")

    return found


def file_table(archive: "SoundArchive") -> list[SoundFile | WaveArchive | Group]:
    """Return resources in the file order required by the loaded archive.

    Named wave archives precede group slots. Unnamed wave archives follow them. Stream placement uses the saved layout
    or the target version when no loaded order exists.
    """
    named = [each for each in archive.wave_archives if each.name is not None]
    unnamed = [each for each in archive.wave_archives if each.name is None]
    groups = archive.groups
    if not any(group.stored for group in groups):
        groups = []

    last = layout_of(archive).stream_files_last
    if last is None:
        last = sar.STREAM_FILES_LAST.available_in(archive.version)

    if not last:
        return [*archive.files, *named, *groups, *unnamed]

    streamed = {id(file) for file in _stream_files(archive)}
    files = [file for file in archive.files if id(file) not in streamed]
    streams = [file for file in archive.files if id(file) in streamed]
    return [*files, *named, *groups, *unnamed, *streams]


def _stream_files(archive: "SoundArchive") -> list[SoundFile]:
    files = []
    for sound in archive.sounds:
        if isinstance(sound, StreamSound):
            files += [file for file in (sound.file, sound.prefetch) if file is not None]

    return files


def group_is_linked(contents: grp.Group) -> bool:
    """Return whether the group contains links. Mixed links and embedded bytes raise UnsupportedError."""
    linked = {item.file is None for item in contents.items}
    if len(linked) > 1:
        raise UnsupportedError("group file mixes embedded files and links")

    return linked == {True}


def unread_buffer_times(version: Version) -> int:
    """Return the SDK field value for versions that ignore the stored buffer count."""
    if sar.UNREAD_BUFFER_TIMES.available_in(version):
        return DEFAULT_STREAM_BUFFER_TIMES

    return 0


def groups_using_files(archive: "SoundArchive") -> dict[int, list[Group]]:
    """Map file identities to distinct groups in archive order."""
    users: dict[int, list[Group]] = {}
    for group in archive.groups:
        for file in {id(entry.file) for entry in group.items}:
            users.setdefault(file, []).append(group)

    return users


def index_of(items: list[Any], item_id: int, item_type: ItemType) -> int:
    found = split_item_id(item_id)
    if found is None or found[0] is not item_type:
        raise FormatError(f"expected a {item_type.name.lower()} ID, got {item_id!r}")

    index = found[1]
    lookup(items, index, item_type.name.lower())
    return index


def item_of(items: list[T], item_id: int, item_type: ItemType) -> T:
    return items[index_of(items, item_id, item_type)]


def optional_item_of(items: list[T], item_id: int, item_type: ItemType) -> T | None:
    """Resolve an optional typed ID. INVALID_ID returns None."""
    if item_id == INVALID_ID:
        return None

    return item_of(items, item_id, item_type)
