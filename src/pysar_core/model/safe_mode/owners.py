"""Locate the archive item or parsed file affected by a history step.

Owners maps lists to their containing fields and parsed objects to their files. File traversal is lazy and refreshes
when another file is parsed. Inserted objects inherit the containing file's ownership during the edit.
"""

import enum
from collections.abc import Iterable, Iterator
from dataclasses import fields, is_dataclass
from typing import TYPE_CHECKING, Any

from pysar_core.model.files import StoredFile
from pysar_core.model.items import LIST_NAMES, Bank, Group, Sound, SoundSet, StreamSound, StreamSoundTrack

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

# These values contain no nested objects that history attribute/list steps can edit.
_PLAIN = (str, bytes, bytearray, memoryview, int, float, enum.Enum, type, type(None))


class Owners:
    """Resolve containing items and parsed files for one edit."""

    def __init__(self, archive: "SoundArchive") -> None:
        self.archive = archive
        self._lists: dict[int, tuple[list[Any], object, str]] | None = None
        self._parts: dict[int, tuple[object, StoredFile]] | None = None
        self._parsed: set[int] = set()

    def list_owner(self, items: list[Any]) -> tuple[object, str] | None:
        """Return the containing item and field or None for unrecognized lists."""
        for name in LIST_NAMES.values():
            if getattr(self.archive, name) is items:
                return self.archive, name

        if self._lists is None:
            self._lists = dict(self._item_lists())

        found = self._lists.get(id(items))
        if found is None or found[0] is not items:
            return None

        return found[1], found[2]

    def file_of(self, part: object) -> StoredFile | None:
        """Find the parsed file containing part. Newly parsed files are discovered lazily."""
        found = self._find(part)
        if found is None and self._more_parsed():
            self._parts = None
            found = self._find(part)

        return found

    def adopt(self, part: object, file: StoredFile) -> None:
        """Associate an inserted object and its descendants with a parsed file."""
        if self._parts is None:
            return

        waiting = [part]
        while waiting:
            each = waiting.pop()
            if isinstance(each, _PLAIN) or id(each) in self._parts:
                continue

            self._parts[id(each)] = (each, file)
            waiting.extend(_inside(each))

    def _find(self, part: object) -> StoredFile | None:
        if self._parts is None:
            self._parts = {}
            self._parsed = set()
            for file in self._files():
                if file.is_loaded:
                    self._parsed.add(id(file))
                    self.adopt(file.contents, file)

        found = self._parts.get(id(part))
        return found[1] if found is not None and found[0] is part else None

    def _more_parsed(self) -> bool:
        return any(file.is_loaded and id(file) not in self._parsed for file in self._files())

    def _files(self) -> Iterator[StoredFile]:
        yield from self.archive.files
        yield from self.archive.wave_archives
        for entry in self.archive.group_items():
            if isinstance(entry.copy, StoredFile):
                yield entry.copy

    def _item_lists(self) -> Iterator[tuple[int, tuple[list[Any], object, str]]]:
        for item in self._items():
            for each in fields(item):
                value = getattr(item, each.name)
                if isinstance(value, list):
                    yield id(value), (value, item, each.name)

    def _items(self) -> Iterator[Sound | StreamSoundTrack | SoundSet | Bank | Group]:
        archive = self.archive
        for sound in archive.sounds:
            yield sound
            if isinstance(sound, StreamSound):
                yield from sound.tracks or ()

        yield from archive.sound_sets
        yield from archive.banks
        yield from archive.groups


def _inside(thing: object) -> Iterable[object]:
    if isinstance(thing, list | tuple | set | frozenset):
        return thing

    if isinstance(thing, dict):
        return [*thing.keys(), *thing.values()]

    if is_dataclass(thing):
        return [getattr(thing, each.name) for each in fields(thing)]

    if hasattr(thing, "__dict__"):
        return vars(thing).values()

    return [getattr(thing, name, None) for name in _slots(type(thing))]


def _slots(kind: type) -> list[str]:
    names = []
    for base in kind.__mro__:
        slots = getattr(base, "__slots__", ())
        names += [slots] if isinstance(slots, str) else list(slots)

    return names
