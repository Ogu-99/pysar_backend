"""Find what an edited archive changed compared with the archive it was opened from.

compare() matches items of each kind by name. Leftover originals are matched in order with the leftover items the
editor didn't add, which finds renames and unnamed items. Files have no names. They are matched through the items that
refer to them and compared byte for byte.

An external file an archive doesn't hold is read from its folder. When neither archive holds it, both would read the
same file, so it counts as unchanged. Give the base archive the data of external files saved over since.
"""

import dataclasses
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from pysar_core.model.archive import SoundArchive
from pysar_core.model.files import Serialized, SoundFile, StoredFile
from pysar_core.model.items import Bank, Group, references_of

NAMED_LISTS = ("players", "banks", "sounds", "sound_sets", "groups")
# Wave archive slots number the bank's wave archives, which are compared as files
FILE_SETTINGS = {(Bank, "wave_archive_slots")}

FilePath = tuple[str | int, ...]


@dataclass(frozen=True, slots=True)
class ItemChange:
    """One item's change. base is None for an added item and edited is None for a removed one.

    settings names the changed fields. A field that refers to files means the item uses another file now.
    """

    base: Any
    edited: Any
    settings: tuple[str, ...] = ()

    @property
    def renamed(self) -> bool:
        return self.base is not None and self.edited is not None and self.base.name != self.edited.name

    @property
    def kind_changed(self) -> bool:
        return self.base is not None and self.edited is not None and type(self.base) is not type(self.edited)


@dataclass(frozen=True, slots=True)
class FileChange:
    """Changed data of an original file.

    owners lists each named original that refers to the file, as its list name, its name in the base archive and the
    path of fields and list indices to the file.
    """

    base: StoredFile
    edited: StoredFile
    owners: tuple[tuple[str, str, FilePath], ...]


@dataclass(slots=True)
class Changes:
    """What compare() found, in list order. matches maps each edited item and file to its original."""

    items: list[ItemChange]
    files: list[FileChange]
    limits: bool
    matches: dict[object, object]

    def __bool__(self) -> bool:
        return bool(self.items or self.files or self.limits)


def compare(base: SoundArchive, edited: SoundArchive) -> Changes:
    """Compare an edited archive with the archive it was opened from. Neither archive is changed."""
    matches: dict[Any, Any] = {}
    for list_name in NAMED_LISTS:
        matches.update(_matched(getattr(base, list_name), getattr(edited, list_name), edited))

    files, owners, moved = _matched_files(base, edited, matches)
    matches.update((file, original) for original, file in files.items())

    items: list[ItemChange] = []
    for list_name in NAMED_LISTS:
        originals = set()
        for item in getattr(edited, list_name):
            original = matches.get(item)
            if original is None:
                items.append(ItemChange(None, item))
                continue

            originals.add(original)
            settings = _changed_settings(original, item, matches) + moved.get(item, ())
            if settings or original.name != item.name or type(original) is not type(item):
                items.append(ItemChange(original, item, settings))

        items += [ItemChange(item, None) for item in getattr(base, list_name) if item not in originals]

    return Changes(items, _changed_files(base, edited, files, owners), base.limits != edited.limits, matches)


def file_paths(item: object) -> Iterator[tuple[FilePath, StoredFile]]:
    """List the files an item refers to with their paths, including the wave archives beside Wii files."""
    for name, kind in references_of(type(item)).items():
        if not issubclass(kind, StoredFile):
            continue

        value = getattr(item, name)
        entries = enumerate(value) if isinstance(value, list) else [(None, value)]
        for index, file in entries:
            if file is None:
                continue

            path: FilePath = (name,) if index is None else (name, index)
            yield path, file
            if isinstance(file, SoundFile) and file.wave_archive is not None:
                yield (*path, "wave_archive"), file.wave_archive


def _matched(base_items: list[Any], edited_items: list[Any], edited: SoundArchive) -> dict[object, object]:
    by_name = {}
    for item in reversed(base_items):
        if item.name is not None:
            by_name[item.name] = item

    matches = {}
    for item in edited_items:
        original = by_name.pop(item.name, None) if item.name is not None else None
        if original is not None:
            matches[item] = original

    _anchor(base_items, edited_items, matches, lambda item: not edited.provenance.added(item))
    return matches


def _anchor(base_items: list[Any], edited_items: list[Any], matches: dict[Any, Any], eligible: Any) -> None:
    """Match each leftover to the leftover original right after the same matched item, like a renamed one.

    matches maps edited items to originals and gains the new pairs.
    """
    position = {item: index for index, item in enumerate(base_items)}
    paired = set(matches.values())
    following = 0
    for item in edited_items:
        original = matches.get(item)
        if original is None and following < len(base_items) and eligible(item):
            candidate = base_items[following]
            if candidate not in paired and type(candidate) is type(item):
                matches[item] = original = candidate
                paired.add(candidate)

        if original is not None and original in position:
            following = position[original] + 1


def _matched_files(
    base: SoundArchive, edited: SoundArchive, matches: dict[Any, Any]
) -> tuple[
    dict[StoredFile, StoredFile], dict[StoredFile, list[tuple[str, str, FilePath]]], dict[object, tuple[str, ...]]
]:
    """Pair original files with their edited versions by what the matched items refer to.

    An original file pairs with the edited file most of its owners refer to. Owners that refer to another file now have
    that field in moved.
    """
    votes: Counter[tuple[StoredFile, StoredFile]] = Counter()
    seen: list[tuple[Any, Any, FilePath, StoredFile, StoredFile]] = []
    for item, original in matches.items():
        paths = dict(file_paths(original))
        for path, file in file_paths(item):
            base_file = paths.get(path)
            if base_file is not None:
                votes[base_file, file] += 1
                seen.append((item, original, path, base_file, file))

    files: dict[StoredFile, StoredFile] = {}
    taken = set()
    # Most votes first. Among equals an original wins over an addition.
    ranked = sorted(votes.items(), key=lambda vote: (-vote[1], edited.provenance.added(vote[0][1])))
    for (base_file, file), _ in ranked:
        if base_file not in files and file not in taken:
            files[base_file] = file
            taken.add(file)

    # Files only groups store have no other owners
    known = {file: base_file for base_file, file in files.items()}
    groups = [(item, original) for item, original in matches.items() if isinstance(item, Group)]
    for group, original in groups:
        _anchor(original.files, group.files, known, lambda file: True)
    files = {base_file: file for file, base_file in known.items()}

    owners: dict[StoredFile, list[tuple[str, str, FilePath]]] = {}
    moved: dict[object, tuple[str, ...]] = {}
    lists = {item: list_name for list_name in NAMED_LISTS for item in getattr(base, list_name)}
    for item, original, path, base_file, file in seen:
        if files.get(base_file) is not file:
            field = str(path[0])
            if field not in moved.get(item, ()):
                moved[item] = (*moved.get(item, ()), field)
        elif original.name is not None:
            owners.setdefault(base_file, []).append((lists[original], original.name, path))

    for _, original in groups:
        for index, entry in enumerate(original.items):
            if entry.file in files and original.name is not None:
                owners.setdefault(entry.file, []).append(("groups", original.name, ("items", index, "file")))

    return files, owners, moved


def _changed_files(
    base: SoundArchive,
    edited: SoundArchive,
    files: dict[StoredFile, StoredFile],
    owners: dict[StoredFile, list[tuple[str, str, FilePath]]],
) -> list[FileChange]:
    changes = []
    serialized = Serialized()
    for base_file, file in files.items():
        if base_file.external_path is not None or file.external_path is not None:
            if base_file.is_empty and file.is_empty:
                continue
            old, new = file_data(base, base_file), file_data(edited, file)
            changed = old is not None and new is not None and old != new
        else:
            changed = not file.has_data(serialized.data(base_file))

        if changed:
            changes.append(FileChange(base_file, file, tuple(owners.get(base_file, ()))))

    return changes


def file_data(archive: SoundArchive, file: StoredFile) -> bytes | None:
    """Get a file's data, reading an external file the archive doesn't hold from its folder. None if it's missing."""
    if file.external_path is None or not file.is_empty:
        return file.data

    found = archive.external_files.find(file.external_path)
    return found.read_bytes() if found is not None else None


def _changed_settings(original: object, item: object, matches: dict[object, object]) -> tuple[str, ...]:
    if isinstance(item, Group):
        return _changed_group(original, item, matches)

    changed = []
    references = references_of(type(item))
    for field in settings_of(type(item)):
        if not hasattr(original, field):
            continue

        old, new = getattr(original, field), getattr(item, field)
        if field in references:
            if isinstance(new, list):
                same = len(old) == len(new) and all(
                    _maps_to(each, was, matches) for each, was in zip(new, old, strict=True)
                )
            else:
                same = _maps_to(new, old, matches)
        else:
            same = old == new

        if not same:
            changed.append(field)

    return tuple(changed)


def _changed_group(original: Any, group: Group, matches: dict[object, object]) -> tuple[str, ...]:
    """Compare a group's settings and its original entries. Entries of added items count as their additions."""
    changed = [
        field
        for field in settings_of(Group)
        if field not in ("items", "loads") and getattr(original, field) != getattr(group, field)
    ]
    stored = [matches.get(entry.file) for entry in group.items]
    if [file for file in stored if file is not None] != [entry.file for entry in original.items]:
        changed.append("items")

    loads = [(matches.get(load.item), load.parts) for load in group.loads if load.item is None or load.item in matches]
    if loads != [(load.item, load.parts) for load in original.loads]:
        changed.append("loads")

    return tuple(changed)


def _maps_to(item: object, original: object, matches: dict[object, object]) -> bool:
    return original is None if item is None else matches.get(item) is original


_SETTINGS: dict[type, tuple[str, ...]] = {}


def settings_of(kind: type) -> tuple[str, ...]:
    """Name the fields compared as settings: all but the name and the references to files."""
    settings = _SETTINGS.get(kind)
    if settings is None:
        references = references_of(kind)
        settings = tuple(
            field.name
            for field in dataclasses.fields(kind)
            if field.name != "name"
            and not (field.name in references and issubclass(references[field.name], StoredFile))
            and not any(issubclass(kind, owner) and field.name == name for owner, name in FILE_SETTINGS)
        )
        _SETTINGS[kind] = settings

    return settings
