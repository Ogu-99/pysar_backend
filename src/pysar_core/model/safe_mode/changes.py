"""Compare protected archive state before and after an edit.

Changes records the first affected value or list state before each history step. Its final check ignores temporary
changes that the edit reverses. Sound-kind replacements may keep an original sound's position and dependent loads.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pysar_core.errors import ProtectedError
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.edit_checks import contains
from pysar_core.model.files import StoredFile
from pysar_core.model.history import InsertItem, RemoveItem, ReplaceItem, SetAttribute, Step, unchanged
from pysar_core.model.items import (
    Bank,
    Group,
    GroupItem,
    GroupLoad,
    SequenceSound,
    Sound,
    SoundSet,
    StreamSound,
    describe,
)
from pysar_core.model.safe_mode import interfaces, places
from pysar_core.model.safe_mode.owners import Owners
from pysar_core.model.safe_mode.rules import GAME, INTERFACE, REFUSALS, REFUSED, Rule, archive_rule, refusal, rule_of

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


@dataclass(slots=True)
class _ChangedList:
    items: list[Any]
    before: list[Any]
    owner: object
    name: str


class Changes:
    """Accumulate the original state needed to validate one history edit."""

    def __init__(self, archive: "SoundArchive") -> None:
        self.archive = archive
        self.owners = Owners(archive)
        self.settings: dict[tuple[int, str], SetAttribute] = {}
        self.lists: dict[int, _ChangedList] = {}
        self.uses: dict[int, interfaces.Use] = {}
        self.kind_changes: list[tuple[Sound, Sound]] = []
        self.replaced: dict[int, Sound] = {}
        self.following: dict[int, object] = {}

    def note(self, step: Step) -> None:
        """Capture relevant state before the history step takes effect."""
        if isinstance(step, SetAttribute):
            self._note_setting(step)
        elif isinstance(step, InsertItem | RemoveItem | ReplaceItem):
            self._note_list(step)

    def refusal(self) -> str | None:
        """Return the first protected contract violation or None."""
        return self._settings_refusal() or self._lists_refusal() or self._lost()

    def _note_setting(self, step: SetAttribute) -> None:
        target = step.target
        # Provenance edits participate in undo but are not game metadata.
        if target is self.archive.provenance:
            return

        rule = self._rule_of(target, step.name)
        if rule is None:
            self._note_part(target, step.new)
        elif rule is GAME or rule is REFUSED:
            self.settings.setdefault((id(target), step.name), step)
        elif rule is INTERFACE:
            self._note_interface(target)

    def _note_list(self, step: InsertItem | RemoveItem | ReplaceItem) -> None:
        items = step.items
        new = step.new if isinstance(step, ReplaceItem) else step.item
        owned = self.owners.list_owner(items)
        if owned is None:
            self._note_part(items, new)
            return

        owner, name = owned
        if owner is self.archive and name == "sounds" and isinstance(step, ReplaceItem):
            self._note_kind_change(step.old, step.new)

        rule = self._rule_of(owner, name)
        if owner is self.archive or rule is GAME:
            self.lists.setdefault(id(items), _ChangedList(items, list(items), owner, name))
        elif rule is INTERFACE:
            self._note_interface(owner)

    def _note_part(self, part: object, new: object) -> None:
        file = self.owners.file_of(part)
        if file is not None:
            self._note_file(file)
            self.owners.adopt(new, file)

    def _note_interface(self, target: object) -> None:
        if isinstance(target, StoredFile):
            self._note_file(target)
        elif isinstance(target, SequenceSound | StreamSound | Bank):
            self._note_use(target)

    def _note_file(self, file: StoredFile) -> None:
        for subject in interfaces.subjects_of(self.archive, file):
            self._note_use(subject)

    def _note_use(self, subject: interfaces.Subject) -> None:
        if id(subject) not in self.uses and not self._added(subject):
            self.uses[id(subject)] = interfaces.use_of(self.archive, subject)

    def _note_kind_change(self, old: Sound, new: Sound) -> None:
        if not self._added(old):
            reason = interfaces.kind_change_refusal(self.archive, old)
            if reason is not None:
                raise ProtectedError(refusal(reason))

        self.kind_changes.append((old, new))
        self.replaced[id(new)] = old
        sets = [each for each in self.archive.sound_sets if contains(each.sounds, old)]
        for sound_set in sets:
            self._follow(sound_set, sound_set.sounds)

        for group in self.archive.groups:
            for load in group.loads:
                if load.item is old or any(load.item is each for each in sets):
                    self._follow(load, group.loads)

    def _follow(self, *changing: object) -> None:
        for each in changing:
            self.following[id(each)] = each

    def _settings_refusal(self) -> str | None:
        for step in self.settings.values():
            target, name = step.target, step.name
            if unchanged(step.old, getattr(target, name)):
                continue

            if self._rule_of(target, name) is REFUSED:
                return REFUSALS[name]

            owner = self._owner(step)
            if owner is None:
                continue

            if name == "name":
                return f"can't rename {type(target).__name__} {step.old!r}"

            return f"can't change the {name.replace('_', ' ')} of {describe(owner)}"

        for old, new in self.kind_changes:
            if contains(self.archive.sounds, new) and new.name != old.name:
                return f"can't rename {describe(old)}"

        return None

    def _owner(self, step: SetAttribute) -> object | None:
        target = step.target
        if id(target) in self.following:
            return None

        if isinstance(target, GroupItem | GroupLoad):
            return self._group_of(target, step)

        if self._added(target) or not self._in_archive(target):
            return None

        return target

    def _group_of(self, target: GroupItem | GroupLoad, step: SetAttribute) -> Group | None:
        marks = self.archive.provenance
        for group in self.archive.groups:
            if self._added(group):
                continue

            if isinstance(target, GroupItem) and contains(group.items, target):
                file = step.old if step.name == "file" else target.file
                return None if marks.added_group_item(group, file) else group

            if isinstance(target, GroupLoad) and contains(group.loads, target):
                return None if marks.added(target) else group

        return None

    def _lists_refusal(self) -> str | None:
        for noted in self.lists.values():
            reason = self._list_refusal(noted)
            if reason is not None:
                return reason

        return None

    def _list_refusal(self, noted: _ChangedList) -> str | None:
        owner, before, after = noted.owner, noted.before, noted.items
        if owner is self.archive:
            # JAudio IDs follow sound-set positions rather than the flat sound list.
            numbered = capabilities_of(self.archive).ids_within_sets
            if numbered and noted.name == "sounds":
                return None

            return places.moved(before, after, self._games, self.replaced)

        if id(after) in self.following or not self._games(owner):
            return None

        if not self._in_archive(owner):
            return None

        if isinstance(owner, Group) and noted.name == "items":
            return places.left_group(self.archive, owner, before, after)

        if isinstance(owner, Group) and noted.name == "loads":
            return places.unloaded(self.archive, owner, before, after)

        numbered = capabilities_of(self.archive).ids_within_sets
        if numbered and isinstance(owner, SoundSet) and noted.name == "sounds":
            return places.moved(before, after, self._games, self.replaced)

        if before != after:
            what = noted.name.replace("_", " ")
            return f"can't change the {what} of {describe(owner)}"

        return None

    def _lost(self) -> str | None:
        for use in self.uses.values():
            reason = interfaces.lost(self.archive, use)
            if reason is not None:
                return reason

        return None

    def _rule_of(self, target: object, name: str) -> Rule | None:
        if target is self.archive:
            return archive_rule(name)

        return rule_of(type(target), name)

    def _games(self, item: object) -> bool:
        return not self._added(item)

    def _added(self, item: object) -> bool:
        return self.archive.provenance.added(item)

    def _in_archive(self, item: object) -> bool:
        try:
            return contains(self.archive.list_of(item), item)
        except TypeError:
            return item is self.archive
