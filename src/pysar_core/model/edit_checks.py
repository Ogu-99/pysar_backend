"""Check names and references at the archive editing boundary.

SoundArchive uses these checks before accepting edits. Referenced items must belong to the same archive.
Names follow each family's namespace rules. Membership checks compare object identity rather than equality.
"""

from typing import TYPE_CHECKING, Any

from pysar_core.errors import EditError
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.files import SoundFile, WaveArchive
from pysar_core.model.items import (
    Bank,
    Group,
    GroupItem,
    GroupLoad,
    Item,
    Player,
    SequenceSound,
    Sound,
    SoundSet,
    StreamSound,
    describe,
    kind_name,
)

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

EXTERNAL_IN_GROUP = "external files cannot be stored in archive groups"
_LOADABLE = (Sound, SoundSet, Bank, WaveArchive)


def check_name(archive: "SoundArchive", item: Item, name: object) -> None:
    """Allow None for unnamed items. Other names must be printable ASCII and unique within the family's namespace."""
    if name is None or isinstance(item, SoundFile):
        return

    if not isinstance(name, str):
        raise EditError(f"expected a string name for {describe(item)}, got {type(name).__name__}")

    if not name:
        raise EditError("name cannot be ''. Use None for an unnamed item")

    if not name.isascii() or not name.isprintable():
        raise EditError(f"name {name!r} contains characters outside printable ASCII")

    for other in namesakes(archive, item):
        if other is not item and other.name == name:
            kind = kind_name(type(other))
            raise EditError(f"a {kind} named {name!r} already exists")


def namesakes(archive: "SoundArchive", item: Item) -> list[Any]:
    """Return all items that share the item's naming namespace."""
    if not capabilities_of(archive).shared_namespace:
        return archive.list_of(item)

    return [
        *archive.sounds,
        *archive.sound_sets,
        *archive.banks,
        *archive.players,
        *archive.groups,
        *archive.wave_archives,
    ]


def check_references(archive: "SoundArchive", item: Item | GroupItem | GroupLoad) -> None:
    """Reject references of the wrong type or references to another archive's items."""
    if isinstance(item, Sound):
        _check_reference(archive, item.file, SoundFile)
        _check_reference(archive, item.player, Player)
        if isinstance(item, SequenceSound):
            for bank in _list_value(item.banks, "banks"):
                _check_reference(archive, bank, Bank)
        elif isinstance(item, StreamSound):
            _check_reference(archive, item.prefetch, SoundFile)
    elif isinstance(item, Bank):
        _check_reference(archive, item.file, SoundFile)
        _check_reference(archive, item.wave_system, SoundFile)
        for wave_archive in _list_value(item.wave_archives, "wave archives"):
            _check_reference(archive, wave_archive, WaveArchive)
    elif isinstance(item, SoundSet):
        for sound in _list_value(item.sounds, "sounds"):
            _check_reference(archive, sound, Sound)

        for wave_archive in _list_value(item.wave_archives, "wave archives"):
            _check_reference(archive, wave_archive, WaveArchive)

        _check_reference(archive, item.file, SoundFile)
    elif isinstance(item, Group):
        _check_group(archive, item)
    elif isinstance(item, GroupItem):
        for group in archive.groups:
            if contains(group.items, item):
                _check_group(archive, group)
    elif isinstance(item, GroupLoad):
        _check_reference(archive, item.item, _LOADABLE)
    elif isinstance(item, SoundFile):
        _check_reference(archive, item.wave_archive, WaveArchive)


def _check_reference(archive: "SoundArchive", reference: object, kind: type | tuple[type, ...]) -> None:
    if reference is None:
        return

    if not isinstance(reference, kind):
        kinds = kind if isinstance(kind, tuple) else (kind,)
        expected = " or ".join(kind_name(each) for each in kinds)
        raise EditError(f"expected a {expected}, got {describe(reference)}")

    check_references_to(archive, reference)


def _check_group(archive: "SoundArchive", group: Group) -> None:
    """Validate assigned group contents while allowing existing duplicate entries.

    Older Nintendo tools store one copy per sound. check_stored_once() rejects duplicates only for new entries.
    """
    kinds: type | tuple[type, ...] = SoundFile
    if capabilities_of(archive).wave_archive_items:
        kinds = (SoundFile, WaveArchive)

    for entry in _list_value(group.items, "items"):
        if not isinstance(entry, GroupItem):
            raise EditError(f"expected a GroupItem in {describe(group)}, got {describe(entry)}")

        if not isinstance(entry.file, kinds):
            raise EditError(f"expected a file in {describe(group)}, got {describe(entry.file)}")

        check_references_to(archive, entry.file)
        if entry.file.is_external:
            raise EditError(f"external file {entry.file.external_path!r} cannot be stored in {describe(group)}")

        copy = entry.copy
        if copy is None:
            continue

        same_kind = type(copy) is type(entry.file)
        if not same_kind or contains(archive.list_of(copy), copy):
            raise EditError(
                f"copy {describe(copy)} must be a separate {type(entry.file).__name__} for {describe(group)}"
            )

        if isinstance(copy, SoundFile):
            _check_reference(archive, copy.wave_archive, WaveArchive)

    for load in _list_value(group.loads, "loads"):
        if not isinstance(load, GroupLoad):
            raise EditError(f"expected a GroupLoad in {describe(group)}, got {describe(load)}")

        if load.item is not None:
            _check_reference(archive, load.item, _LOADABLE)


def check_references_to(archive: "SoundArchive", item: object) -> None:
    if not contains(archive.list_of(item), item):
        raise EditError(f"item {describe(item)} is not part of this archive")


def contains(items: list[Any], item: object) -> bool:
    """Compare identity so equal values from different archives remain distinct."""
    return any(existing is item for existing in items)


def index_of(items: list[Any], item: object) -> int:
    """Find an item's position by identity.

    Raises:
        EditError: If the item is absent from the archive list.
    """
    for index, existing in enumerate(items):
        if existing is item:
            return index

    raise EditError(f"cannot find {describe(item)} in this archive")


def check_stored_once(group: Group, entry: GroupItem) -> None:
    for other in group.items:
        if other is not entry and other.file is entry.file:
            raise EditError(f"file {describe(entry.file)} is already stored in {describe(group)}")


def check_each_stored_once(group: Group) -> None:
    stored: set[int] = set()
    for entry in group.items:
        if id(entry.file) in stored:
            raise EditError(f"duplicate file {describe(entry.file)} in {describe(group)}")

        stored.add(id(entry.file))


def check_index(items: list[Any], index: int, *, insert: bool) -> None:
    """Check an index before a list edit.

    The end position is valid only for insertion. Moves remove the item before inserting it again.
    """
    last = len(items) if insert else len(items) - 1
    if not 0 <= index <= last:
        raise EditError(f"index {index!r} is outside the list (expected 0 through {last})")


def _list_value(value: object, what: str) -> list[Any]:
    if not isinstance(value, list):
        raise EditError(f"expected a list for {what}, got {type(value).__name__}")

    return value
