"""Validate names, references and positions before archive edits.

SoundArchive uses these checks at its editing boundary. References must name
items in the same archive, and names follow the format family's namespace.
Membership and position lookups compare object identity, not equality.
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

EXTERNAL_IN_GROUP = "External files aren't stored in the archive or its groups."
_LOADABLE = (Sound, SoundSet, Bank, WaveArchive)


def check_name(archive: "SoundArchive", item: Item, name: object) -> None:
    """Refuse a name for an item that isn't valid, or that another item has."""
    if name is None or isinstance(item, SoundFile):
        return

    if not isinstance(name, str):
        raise EditError(f"A name has to be a string, not {type(name).__name__}.")

    if not name:
        raise EditError("A name can't be empty. Use None for no name.")

    if not name.isascii() or not name.isprintable():
        raise EditError(f"The name {name!r} has characters other than printable ASCII.")

    for other in namesakes(archive, item):
        if other is not item and other.name == name:
            kind = kind_name(type(other))
            raise EditError(f"There is a {kind} named {name!r} already.")


def namesakes(archive: "SoundArchive", item: Item) -> list[Any]:
    """Return the items whose names an item's name has to differ from."""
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
    """Check that what an item refers to is in the archive and fits."""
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
        raise EditError(f"Expected a {expected}, got {describe(reference)}.")

    check_references_to(archive, reference)


def _check_group(archive: "SoundArchive", group: Group) -> None:
    """Check what add_to_group() checks, for groups set directly.

    A group may store a file more than once, since Nintendo's older tools
    store it once for every sound that plays it. Only new entries of a
    file that a group stores already are refused, by check_stored_once().
    """
    kinds: type | tuple[type, ...] = SoundFile
    if capabilities_of(archive).wave_archive_items:
        kinds = (SoundFile, WaveArchive)

    for entry in _list_value(group.items, "items"):
        if not isinstance(entry, GroupItem):
            raise EditError(f"A group holds group items, not {describe(entry)}.")

        if not isinstance(entry.file, kinds):
            raise EditError(f"Every item of {describe(group)} needs a file.")

        check_references_to(archive, entry.file)
        if entry.file.is_external:
            raise EditError(EXTERNAL_IN_GROUP)

        copy = entry.copy
        if copy is None:
            continue

        same_kind = type(copy) is type(entry.file)
        if not same_kind or contains(archive.list_of(copy), copy):
            raise EditError("A group copy must be a separate file of the same kind.")

        if isinstance(copy, SoundFile):
            _check_reference(archive, copy.wave_archive, WaveArchive)

    for load in _list_value(group.loads, "loads"):
        if not isinstance(load, GroupLoad):
            raise EditError(f"A group's loads are GroupLoads, not {describe(load)}.")

        if load.item is not None:
            _check_reference(archive, load.item, _LOADABLE)


def check_references_to(archive: "SoundArchive", item: object) -> None:
    """Refuse an item to refer to that isn't part of the archive."""
    if not contains(archive.list_of(item), item):
        raise EditError(f"{describe(item)} isn't part of this archive.")


def contains(items: list[Any], item: object) -> bool:
    """Return whether a list holds an item itself, not just an equal one."""
    return any(existing is item for existing in items)


def index_of(items: list[Any], item: object) -> int:
    """Return the position of an item itself in a list of the archive.

    Raises EditError for an item that the list doesn't hold, which isn't
    part of the archive.
    """
    for index, existing in enumerate(items):
        if existing is item:
            return index

    raise EditError(f"{describe(item)} isn't part of this archive.")


def check_stored_once(group: Group, entry: GroupItem) -> None:
    """Refuse an entry of a group if another one stores the same file."""
    for other in group.items:
        if other is not entry and other.file is entry.file:
            raise EditError(f"{describe(group)} stores the file already.")


def check_each_stored_once(group: Group) -> None:
    """Refuse a new group if two of its entries store the same file."""
    stored: set[int] = set()
    for entry in group.items:
        if id(entry.file) in stored:
            raise EditError(f"{describe(group)} stores the file already.")

        stored.add(id(entry.file))


def check_index(items: list[Any], index: int, *, insert: bool) -> None:
    """Refuse a position outside a list.

    Moving an item takes it out of the list first, so the end of the list is
    only a valid position for inserting.
    """
    last = len(items) if insert else len(items) - 1
    if not 0 <= index <= last:
        raise EditError(f"Position {index} is outside the list. Valid positions are 0 to {last}.")


def _list_value(value: object, what: str) -> list[Any]:
    if not isinstance(value, list):
        raise EditError(f"The {what} have to be a list, not {type(value).__name__}.")

    return value
