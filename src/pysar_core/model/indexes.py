"""Cache archive name lookups and reverse item references.

SoundArchive keeps an ItemIndex for each committed history revision. Names
and users are built lazily, preserving archive lookup order. Active edits
bypass the index, and direct mutations outside History are not tracked.

Wave archive users are excluded because finding them can require parsing file
contents. SoundArchive resolves those references itself.
"""

from typing import TYPE_CHECKING, Any

from pysar_core.model.files import SoundFile, WaveArchive
from pysar_core.model.items import LIST_NAMES, REFERENCES, Item

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

# The lists of items with names, in the order that names are looked up in.
NAMED_LISTS = tuple(name for kind, name in LIST_NAMES.items() if kind is not SoundFile)

Users = dict[int, tuple[object, list[Any]]]


class ItemIndex:
    """Look up names and users for one archive revision."""

    def __init__(self, archive: "SoundArchive") -> None:
        self._archive = archive
        self._history = archive.history
        self._revision = archive.history.revision
        self._names: dict[str, dict[str, Any]] | None = None
        self._users: Users | None = None

    def describes(self, archive: "SoundArchive") -> bool:
        """Return whether the index describes the archive as it is now."""
        history = archive.history
        same_edits = history is self._history and history.revision == self._revision
        return archive is self._archive and same_edits and not history.editing

    def named(self, items: str, name: str) -> Any:
        """Return the first matching item in a named list, or None."""
        if self._names is None:
            archive = self._archive
            lists = {each: getattr(archive, each) for each in NAMED_LISTS}
            self._names = {each: _by_name(listed) for each, listed in lists.items()}

        return self._names[items].get(name)

    def users(self, item: Item) -> list[Any]:
        """Return distinct users in SoundArchive.users() order.

        Wave archive users are not indexed. The returned list can be modified
        without changing the index.
        """
        if self._users is None:
            self._users = _users_of_items(self._archive)

        found = self._users.get(id(item))
        if found is None or found[0] is not item:
            return []

        return list(found[1])


def _by_name(items: list[Any]) -> dict[str, Any]:
    named: dict[str, Any] = {}
    for item in items:
        if item.name is not None:
            named.setdefault(item.name, item)

    return named


def _users_of_items(archive: "SoundArchive") -> Users:
    users: Users = {}
    seen: set[tuple[int, int]] = set()

    def add(item: object, user: object) -> None:
        reference = (id(item), id(user))
        if not isinstance(item, WaveArchive) and reference not in seen:
            seen.add(reference)
            users.setdefault(id(item), (item, []))[1].append(user)

    for kind, references in REFERENCES.items():
        items = [each for each in archive.list_of_kind(kind) if isinstance(each, kind)]
        for name, referenced in references.items():
            if issubclass(referenced, WaveArchive):
                continue

            for user in items:
                value = getattr(user, name)
                values = value if isinstance(value, list) else [value]
                for each in values:
                    if isinstance(each, referenced):
                        add(each, user)

    for group in archive.groups:
        loaded = [load.item for load in group.loads if load.item is not None]
        for each in [*group.files, *loaded]:
            add(each, group)

    return users
