"""Own archive items and record validated edits.

SoundArchive keeps references within one archive and groups changes into undoable history entries. Use
model.opening.open_archive() to load existing data. Direct attribute assignment bypasses these editing checks.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from typing import Any, TypeVar

from pysar_core.binary import Parts
from pysar_core.errors import EditError, WriteError
from pysar_core.filesystem import ContainedPath, StrPath
from pysar_core.formats import FileKind
from pysar_core.formats.support import Target, platform_support
from pysar_core.model import provenance
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.edit_checks import (
    EXTERNAL_IN_GROUP,
    check_each_stored_once,
    check_index,
    check_name,
    check_references,
    check_references_to,
    check_stored_once,
    contains,
    index_of,
    namesakes,
)
from pysar_core.model.external_files import ExternalFiles
from pysar_core.model.families import ARCHIVE_FORMATS, archive_format
from pysar_core.model.files import SoundFile, StoredFile, WaveArchive
from pysar_core.model.history import History
from pysar_core.model.indexes import NAMED_LISTS, ItemIndex
from pysar_core.model.items import (
    REFERENCES,
    Bank,
    Group,
    GroupFile,
    GroupItem,
    GroupLoad,
    Item,
    Player,
    PlayerLimits,
    SequenceSound,
    Sound,
    SoundSet,
    StreamSound,
    WaveSound,
    describe,
    in_use_error,
    list_name,
    references_of,
    refers_to,
)
from pysar_core.model.nitro.sequences import sequence_archive_of
from pysar_core.model.provenance import Provenance
from pysar_core.model.safe_mode import SafeMode
from pysar_core.model.saving import save_archive
from pysar_core.model.wave_archive_numbers import named_indices, renumber, slot_files, wave_archives_named_by
from pysar_core.model.wave_systems import bank_systems
from pysar_core.platform import Family, Platform
from pysar_core.versions import Version

FIRST_NAME_NUMBER = 2
S = TypeVar("S", bound=Sound)


class SoundArchive:
    """An editable archive with identity-based references and undo history.

    A Platform selects its newest target. Pass a Target to choose explicit format versions.
    """

    def __init__(self, target: Target | Platform = Platform.WII) -> None:
        if isinstance(target, Platform):
            target = Target.newest(target)

        self.target = target
        self.sounds: list[Sound] = []
        self.sound_sets: list[SoundSet] = []
        self.banks: list[Bank] = []
        self.players: list[Player] = []
        self.groups: list[Group] = []
        self.files: list[SoundFile] = []
        self.wave_archives: list[WaveArchive] = []
        self.limits = PlayerLimits()
        self.names_left_out = False
        # Unknown trailing bytes cannot be relocated after archive edits.
        self.trailer = b""
        self.history = History()
        self.provenance = Provenance()
        self.path: Path | None = None
        # Unchanged external files can remain in earlier Save As directories.
        self.external_folders: list[Path] = []
        # Chosen by the user, such as a game folder. Saving keeps them.
        self.search_folders: list[Path] = []
        self.picked_files: dict[str, Path] = {}
        self.opened_from: ContainedPath | None = None
        self._index: ItemIndex | None = None

    @property
    def directory(self) -> Path | None:
        return None if self.path is None else self.path.parent

    @property
    def external_files(self) -> ExternalFiles:
        """Search picked files, then the archive directory, search folders and retained Save As locations."""
        own = [] if self.directory is None else [self.directory]
        found = ExternalFiles(*own, *self.search_folders, *self.external_folders)
        found.picked.update(self.picked_files)
        return found

    @property
    def safe_mode(self) -> bool:
        """Whether recorded edits preserve the original game-facing contracts."""
        return self.history.guard is not None

    @safe_mode.setter
    def safe_mode(self, on: bool) -> None:
        if on != self.safe_mode:
            self.history.guard = SafeMode(self) if on else None

    @contextmanager
    def safely(self) -> Iterator[None]:
        """Enable safe mode for this block and restore its previous state on exit."""
        was_on = self.safe_mode
        self.safe_mode = True
        try:
            yield
        finally:
            self.safe_mode = was_on

    def __repr__(self) -> str:
        counts = (
            f"{len(self.sounds)} sounds, {len(self.banks)} banks, {len(self.groups)} groups, {len(self.files)} files"
        )
        return f"<SoundArchive {self.platform.value}, {counts}>"

    @property
    def platform(self) -> Platform:
        return self.target.platform

    @property
    def family(self) -> Family:
        return self.target.family

    @property
    def version(self) -> Version:
        """The archive-root format version. Assignment does not convert settings."""
        return self.target.version(FileKind.SOUND_ARCHIVE)

    @version.setter
    def version(self, version: Version) -> None:
        self.target = self.target.with_version(FileKind.SOUND_ARCHIVE, version)

    def unstorable_settings(self) -> Iterator[tuple[object, str]]:
        """Yield each item and attribute that the target family cannot store."""
        capabilities = capabilities_of(self)
        if self.sound_sets and not capabilities.sound_sets:
            yield self, "sound_sets"

        if self.names_left_out and not capabilities.names_left_out:
            yield self, "names_left_out"

        items = [*self.sounds, *self.sound_sets, *self.players, *self.groups, *self.files, *self.wave_archives]
        for item in [*items, self.limits]:
            for (kind, name), value in capabilities.unstored.items():
                if isinstance(item, kind) and getattr(item, name) != value:
                    yield item, name

    def check_storable(self) -> None:
        """Raise WriteError for the first unsupported setting."""
        for item, name in self.unstorable_settings():
            setting = name.replace("_", " ")
            platform = self.platform.value
            raise WriteError(f"cannot store {setting!r} of {describe(item)} on {platform!r}")

    def set_target(self, target: Target) -> None:
        """Change output versions in one undoable edit.

        Existing files keep their versions. The family adapter converts settings whose meanings differ between versions.
        The platform and family must remain unchanged.
        """
        if target.platform is not self.platform:
            raise EditError(f"cannot change archive platform from {self.platform.value!r} to {target.platform.value!r}")

        if target.family is not self.family:
            raise EditError(
                f"cannot change archive family from {self.family.display_name!r} to {target.family.display_name!r}"
            )

        old = self.version
        with self.history.edit("Change the versions the archive is saved in"):
            self.history.set(self, "target", target)

            module = ARCHIVE_FORMATS.get(self.family)
            if module is not None:
                module.retarget(self, old, self.version)

    def to_bytes(self, *, reuse_file_block: bool = True) -> bytes:
        """Serialize the archive root.

        Args:
            reuse_file_block: Preserve the original file block when its data is unchanged. False rebuilds its layout.
        """
        return bytes(self.to_parts(reuse_file_block=reuse_file_block))

    def save(self, path: StrPath) -> None:
        """Write the root and companion files after any active edit finishes.

        Failed writes keep the path and saved-history marker unchanged. Earlier companion writes may remain on disk.
        """
        save_archive(self, path)

    def to_parts(self, *, reuse_file_block: bool = True) -> Parts:
        """Serialize the root as ordered parts without joining borrowed file data."""
        save_parts = archive_format(self.family, self.platform).save_parts
        return save_parts(self, reuse_file_block=reuse_file_block)

    def sound(self, name: str) -> Sound | None:
        found: Sound | None = self.named_in("sounds", name)
        return found

    def bank(self, name: str) -> Bank | None:
        found: Bank | None = self.named_in("banks", name)
        return found

    def player(self, name: str) -> Player | None:
        found: Player | None = self.named_in("players", name)
        return found

    def group(self, name: str) -> Group | None:
        found: Group | None = self.named_in("groups", name)
        return found

    def named(self, name: str) -> Item | None:
        """Return the first named item in NAMED_LISTS order or None."""
        for items in NAMED_LISTS:
            found: Item | None = self.named_in(items, name)
            if found is not None:
                return found

        return None

    def named_in(self, items: str, name: str) -> Any:
        """Return the first matching item in the named archive list or None."""
        index = self._indexed()
        if index is not None and items in NAMED_LISTS:
            return index.named(items, name)

        listed = getattr(self, items)
        named = (item for item in listed if getattr(item, "name", None) == name)
        return next(named, None)

    def users(self, item: Item) -> list[Any]:
        """Return each referring item once.

        Includes group loads and group copies. Wave references encoded as numeric archive indices also count.
        """
        index = self._indexed()
        named_system = (
            capabilities_of(self).wave_system_ids and isinstance(item, SoundFile) and item.kind is FileKind.WAVE_SYSTEM
        )
        if index is not None and not isinstance(item, WaveArchive) and not named_system:
            return index.users(item)

        users: list[Any] = []
        for kind, references in REFERENCES.items():
            if kind is SoundFile and isinstance(item, WaveArchive):
                users += self.files_using(item)
                continue

            items = self.list_of_kind(kind)
            for name, referenced in references.items():
                if isinstance(item, referenced):
                    users += [user for user in items if isinstance(user, kind) and refers_to(user, name, item)]

        if named_system:
            users.extend(bank for bank in self.banks if contains(bank_systems(self, bank), item))

        named = None
        newer = capabilities_of(self).wave_archive_items
        if newer and isinstance(item, WaveArchive):
            named = index_of(self.wave_archives, item)

        for group in self.groups:
            stores = isinstance(item, GroupFile) and _stores(group, item)
            copies = _copies_play_from(group, item, named)
            if stores or _loads(group, item) or copies:
                users.append(group)

        return list({id(user): user for user in users}.values())

    def _indexed(self) -> ItemIndex | None:
        if self.history.editing:
            return None

        if self._index is None or not self._index.describes(self):
            self._index = ItemIndex(self)

        return self._index

    def files_using(self, wave_archive: WaveArchive, *, copies: bool = False) -> list[SoundFile]:
        """Find files that reference the wave archive by identity or numeric index.

        Args:
            copies: Include embedded group copies when the family stores their wave references independently.
        """
        capabilities = capabilities_of(self)
        if capabilities.bank_wave_archive_slots or capabilities.wave_systems:
            return slot_files(self, wave_archive)

        files = self.files_and_copies() if copies else self.files
        index = None
        if capabilities_of(self).wave_archive_items:
            index = index_of(self.wave_archives, wave_archive)

        return [
            file
            for file in files
            if file.wave_archive is wave_archive or (index is not None and index in wave_archives_named_by(file))
        ]

    def named_wave_archives(self) -> list[WaveArchive]:
        """Return wave archives referenced by numeric IDs in NintendoWare files."""
        named = named_indices(self)
        return [each for index, each in enumerate(self.wave_archives) if index in named]

    @contextmanager
    def _numbered_edit(self, description: str, items: list[Any]) -> Iterator[None]:
        with self.history.edit(description):
            newer = capabilities_of(self).wave_archive_items
            if items is not self.wave_archives or not newer:
                yield
                return

            before = list(self.wave_archives)
            yield
            after = {id(each): index for index, each in enumerate(self.wave_archives)}
            numbers = {old: after[id(each)] for old, each in enumerate(before) if after.get(id(each), old) != old}
            renumber(self, numbers)

    def files_and_copies(self) -> list[SoundFile]:
        copies = [entry.copy for entry in self.group_items() if isinstance(entry.copy, SoundFile)]
        return [*self.files, *copies]

    def group_copies(self, file: SoundFile) -> list[SoundFile]:
        return [entry.copy for entry in self.group_items() if entry.file is file and isinstance(entry.copy, SoundFile)]

    def group_items(self) -> Iterator[GroupItem]:
        for group in self.groups:
            yield from group.items

    def groups_of(self, file: GroupFile) -> list[Group]:
        return [group for group in self.groups if _stores(group, file)]

    def files_only_in(self, group: Group) -> list[GroupFile]:
        """Return each file embedded exclusively in this group."""
        storing: dict[int, set[int]] = {}
        for each in self.groups:
            for entry in each.items:
                storing.setdefault(id(entry.file), set()).add(id(each))

        files: dict[int, GroupFile] = {}
        for entry in group.items:
            if storing.get(id(entry.file)) == {id(group)}:
                files.setdefault(id(entry.file), entry.file)

        return list(files.values())

    def list_of(self, item: object) -> list[Any]:
        return self.list_of_kind(type(item))

    def list_of_kind(self, kind: type) -> list[Any]:
        """Return the owning archive list. Raise TypeError for unsupported item types."""
        items: list[Any] = getattr(self, list_name(kind))
        return items

    def _is_group_copy(self, file: SoundFile) -> bool:
        return any(entry.copy is file for entry in self.group_items())

    def free_name(self, item: Item, name: str) -> str:
        """Keep an available name or append the first unused numeric suffix."""
        taken = {other.name for other in namesakes(self, item) if other is not item}
        number = FIRST_NAME_NUMBER
        free = name
        while free in taken:
            free = f"{name}_{number}"
            number += 1

        return free

    def add(self, item: Item, index: int | None = None) -> None:
        """Insert an item after validating its name and references.

        Referenced items must already belong to this archive. Default sound settings are adapted to the target family.
        The insertion and those adjustments form one undoable edit.
        """
        if type(item) is Sound:
            raise EditError("cannot add a plain Sound. Choose a stream or wave or sequence sound")

        support = platform_support(self.family, self.platform)
        wave_sounds = FileKind.WAVE_SOUND in support.versions
        if isinstance(item, WaveSound) and not wave_sounds:
            raise EditError(f"cannot add wave sounds to {self.platform.value!r} archives")

        items = self.list_of(item)
        if contains(items, item):
            raise EditError(f"cannot add {describe(item)} twice")

        if isinstance(item, SoundFile) and self._is_group_copy(item):
            raise EditError("cannot add an embedded group copy as an archive file")

        if index is None:
            index = len(items)
        else:
            check_index(items, index, insert=True)

        check_name(self, item, getattr(item, "name", None))
        check_references(self, item)
        if isinstance(item, Group):
            check_each_stored_once(item)

        with self._numbered_edit(f"Add {describe(item)}", items):
            if isinstance(item, Sound):
                self._platform_defaults(item)

            self.history.insert(items, index, item)
            provenance.mark(self, item)
            if isinstance(item, Group):
                for entry in item.items:
                    provenance.mark_group_item(self, item, entry.file)

    def _platform_defaults(self, sound: Sound) -> None:
        new = type(sound)(name=None, file=None, player=None)
        unstored = capabilities_of(self).unstored
        for (kind, name), value in unstored.items():
            if not isinstance(sound, kind):
                continue

            current = getattr(sound, name)
            if current == getattr(new, name) and current != value:
                self.history.set(sound, name, deepcopy(value))

    def remove(self, item: Item) -> None:
        """Remove an item if no remaining item requires it.

        Group storage entries are removed with files. Group loads still count as references. A DS sequence-archive sound
        leaves its set before removal. An emptied set retains the shared sequence file.
        """
        check_references_to(self, item)
        users = self.users(item)
        if isinstance(item, GroupFile):
            users = [user for user in users if not isinstance(user, Group) or _loads(user, item)]

        archived = sequence_archive_of(self, item) if isinstance(item, Sound) else None
        users = [user for user in users if user is not archived]
        if isinstance(item, SoundSet):
            users += [sound for sound in item.sounds if sequence_archive_of(self, sound) is item]

        if users:
            raise in_use_error(item, users)

        with self._numbered_edit(f"Remove {describe(item)}", self.list_of(item)):
            if isinstance(item, GroupFile):
                for group in self.groups_of(item):
                    self._remove_entries(group, item)

            if isinstance(item, Sound) and archived is not None:
                self.history.remove(archived.sounds, item)
                if not archived.sounds:
                    self.history.set(archived, "file", item.file)

            self.history.remove(self.list_of(item), item)

    def move(self, item: Item, index: int) -> None:
        """Change an item position and update affected numeric wave references."""
        check_references_to(self, item)
        items = self.list_of(item)
        check_index(items, index, insert=False)
        with self._numbered_edit(f"Move {describe(item)}", items):
            self.history.remove(items, item)
            self.history.insert(items, index, item)

    def duplicate(self, sound: S, name: str | None) -> S:
        """Insert a sound copy immediately after its source.

        Playback settings are independent. File and player references remain shared. Bank references also remain shared.
        DS sequence-archive sounds join the same set.
        """
        check_references_to(self, sound)
        # Deep copying settings must preserve references to archive-owned dependencies.
        shared: list[object] = [sound.file, sound.player]
        if isinstance(sound, StreamSound):
            shared.append(sound.prefetch)

        if isinstance(sound, SequenceSound):
            shared.extend(sound.banks)

        memo: dict[int, Any] = {id(item): item for item in shared}
        copy = deepcopy(sound, memo)
        copy.name = name
        archived = sequence_archive_of(self, sound)
        with self.history.edit(f"Duplicate {describe(sound)}"):
            self.add(copy, index_of(self.sounds, sound) + 1)
            if archived is not None:
                position = index_of(archived.sounds, sound) + 1
                self.history.insert(archived.sounds, position, copy)

        return copy

    def replace_references(self, old: Item, new: Item) -> None:
        """Redirect references to another item of the same type.

        Group storage entries keep the old file until it is removed. Group loads and copies follow the replacement.
        """
        if type(old) is not type(new):
            raise EditError(f"cannot replace {describe(old)} with a different item type: {describe(new)}")

        check_references_to(self, new)
        with self.history.edit(f"Replace {describe(old)} with {describe(new)}"):
            for user in self.users(old):
                if isinstance(user, Group):
                    self._replace_in_copies(user, old, new)
                    self._replace_in_loads(user, old, new)
                else:
                    self._replace_in(user, old, new)

            if isinstance(old, WaveArchive):
                old_index = index_of(self.wave_archives, old)
                new_index = index_of(self.wave_archives, new)
                renumber(self, {old_index: new_index})

    def _replace_in(self, user: object, old: Item, new: Item) -> None:
        for name in references_of(type(user)):
            value = getattr(user, name)
            if not isinstance(value, list):
                if value is old:
                    self.history.set(user, name, new)

                continue

            for index, reference in enumerate(value):
                if reference is old:
                    self.history.replace(value, index, new)

    def _replace_in_copies(self, group: Group, old: Item, new: Item) -> None:
        if not isinstance(old, WaveArchive):
            return

        for entry in group.items:
            copy = entry.copy
            if isinstance(copy, SoundFile) and copy.wave_archive is old:
                self.history.set(copy, "wave_archive", new)

    def _replace_in_loads(self, group: Group, old: Item, new: Item) -> None:
        for load in group.loads:
            if load.item is old:
                self.history.set(load, "item", new)

    def rename(self, item: Item, name: str | None) -> None:
        """Set an available name or use None for an unnamed item."""
        if isinstance(item, SoundFile):
            raise EditError("cannot rename a SoundFile because files have no item names")

        check_references_to(self, item)
        check_name(self, item, name)
        with self.history.edit(f"Rename {describe(item)} to {name!r}"):
            self.history.set(item, "name", name)

    def set(self, target: object, **values: Any) -> None:
        """Change attributes in one undoable edit.

        Item names and references are validated. Parsed file objects may also be edited through this method.
        """
        if isinstance(target, Item):
            group_copy = isinstance(target, StoredFile) and any(entry.copy is target for entry in self.group_items())
            if not group_copy:
                check_references_to(self, target)
        elif isinstance(target, GroupItem | GroupLoad):
            entries = (group.items if isinstance(target, GroupItem) else group.loads for group in self.groups)
            if not any(contains(items, target) for items in entries):
                raise EditError(f"cannot edit {describe(target)} because it is not part of this archive")

        new_file = False
        if isinstance(target, GroupItem) and "file" in values:
            new_file = values["file"] is not target.file

        names = ", ".join(name.replace("_", " ") for name in values)
        with self.history.edit(f"Change {names}"):
            for name, value in values.items():
                if name == "name" and isinstance(target, Item):
                    check_name(self, target, value)

                self.history.set(target, name, value)

            if isinstance(target, Item | GroupItem | GroupLoad):
                check_references(self, target)

            if isinstance(target, GroupItem) and new_file:
                for group in self.groups:
                    if contains(group.items, target):
                        check_stored_once(group, target)

    def replace_file_data(self, file: StoredFile, data: bytes) -> None:
        """Replace file bytes and discard embedded group copies.

        An external file retains the replacement until save(). Available original external data is retained for undo.
        """
        check_references_to(self, file)
        # Undo after saving must restore the original external bytes.
        self.hold_external_data(file)
        with self.history.edit("Replace file data"):
            file.replace_data(data, self.history)

            for group in self.groups:
                for entry in group.items:
                    if entry.file is file and entry.copy is not None:
                        self.history.set(entry, "copy", None)

    def hold_external_data(self, file: StoredFile) -> bool:
        """Load an empty external file from the search paths without recording an edit.

        Held data is saved like edited data, so Save As writes a copy to the new folder.

        Returns:
            False when the file has no data because its external file is missing.
        """
        path = file.external_path
        if path is not None and file.is_empty:
            found = self.external_files.find(path)
            if found is not None:
                file.hold_data(found.read_bytes())

        return not file.is_empty

    def add_to_group(self, group: Group, file: GroupFile, index: int | None = None) -> None:
        """Embed a file once in a group. Both must belong to this archive."""
        if not capabilities_of(self).stores(Group, "items"):
            platform = self.platform.value
            raise EditError(f"cannot embed files in {platform!r} groups because those groups only record loads")

        if file.is_external:
            raise EditError(EXTERNAL_IN_GROUP)

        if _stores(group, file):
            raise EditError(f"cannot add the same file to {describe(group)} twice")

        check_references_to(self, group)
        check_references_to(self, file)
        if index is None:
            index = len(group.items)
        else:
            check_index(group.items, index, insert=True)

        with self.history.edit(f"Add file to {describe(group)}"):
            self.history.insert(group.items, index, GroupItem(file))
            provenance.mark_group_item(self, group, file)

    def remove_from_group(self, group: Group, file: GroupFile) -> None:
        """Remove every storage entry for the file from this group."""
        check_references_to(self, group)
        check_references_to(self, file)
        if not _stores(group, file):
            raise EditError(f"cannot remove a file that {describe(group)} does not store")

        with self.history.edit(f"Remove file from {describe(group)}"):
            self._remove_entries(group, file)

    def _remove_entries(self, group: Group, file: GroupFile) -> None:
        entries = [entry for entry in group.items if entry.file is file]
        for entry in entries:
            self.history.remove(group.items, entry)


def _stores(group: Group, file: object) -> bool:
    return any(entry.file is file for entry in group.items)


def _loads(group: Group, item: object) -> bool:
    return any(load.item is item for load in group.loads)


def _copies_play_from(group: Group, wave_archive: object, index: int | None) -> bool:
    for entry in group.items:
        copy = entry.copy
        if not isinstance(copy, SoundFile):
            continue

        if copy.wave_archive is wave_archive:
            return True

        if index is not None and index in wave_archives_named_by(copy):
            return True

    return False
