"""Check which operations of a patch apply to an archive, and apply them.

check() reports for each operation whether it applies and why not, without changing the archive. apply() applies the
operations that do as one undoable edit and reports the outcome of each. Operations apply in the patch's order.

Items are found by kind and name. Settings that refer to other items need items of those names. Changed file data
only applies where the file is the original the patch was made from. Added sounds are pasted, which converts them for
another platform when needed.
"""

import enum
import tempfile
import types
import typing
import zlib
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

from pysar_core.errors import InUseError, PysarCoreError
from pysar_core.formats import deltas
from pysar_core.host.handles import Handles
from pysar_core.host.values import from_json
from pysar_core.model.archive import SoundArchive
from pysar_core.model.external_files import write_external_file
from pysar_core.model.files import MAGIC_SIZE, StoredFile
from pysar_core.model.items import LIST_NAMES, Player, list_name
from pysar_core.opening import open_data
from pysar_core.pasting import paste_sound
from pysar_core.patches.changes import file_data
from pysar_core.patches.patch import Action, Operation, Patch

ITEM_TYPES = tuple(LIST_NAMES)


class Skip(enum.StrEnum):
    MISSING = "missing"
    """The archive has no item of that kind and name."""
    OTHER_KIND = "other kind"
    """The item has none of some settings, like a stream sound for wave sound settings."""
    NEEDS = "needs"
    """A setting refers to an item the archive doesn't have. The detail names it."""
    OTHER_DATA = "other data"
    """The file isn't the original the patch was made from."""
    TAKEN = "taken"
    """Another item has the name already."""
    IN_USE = "in use"
    """Other items still use the item to remove."""
    FAILED = "failed"
    """Applying failed. The detail is the error."""


@dataclass(frozen=True, slots=True)
class Outcome:
    """Whether an operation applies. notes are what pasting an added sound couldn't keep."""

    operation: Operation
    skip: Skip | None = None
    detail: str | None = None
    notes: tuple[str, ...] = ()

    @property
    def applies(self) -> bool:
        return self.skip is None


def check(patch: Patch, target: SoundArchive) -> list[Outcome]:
    """Tell which operations apply to target as it is. Settings may refer to players the patch adds."""
    applying = _Applying(patch, target)
    return [applying.check(operation) for operation in patch.operations]


def apply(patch: Patch, target: SoundArchive, description: str | None = None) -> list[Outcome]:
    """Apply what applies as one undoable edit. An operation that fails is undone and reported as FAILED.

    Args:
        description: The edit's name for undo. None names it after the patch.

    Raises:
        FormatError: If the patch's content archive is damaged.
    """
    applying = _Applying(patch, target)
    outcomes = []
    with (
        tempfile.TemporaryDirectory(prefix="pysar-patch-") as directory,
        target.history.edit(description or f"Apply {patch.name}"),
    ):
        for path, data in patch.external.items():
            write_external_file(Path(directory), path, data)

        for operation in patch.operations:
            outcome = applying.check(operation)
            if outcome.applies:
                try:
                    with target.history.edit(f"Apply {patch.name}"):
                        outcome = applying.apply(operation, Path(directory))
                except InUseError:
                    outcome = Outcome(operation, Skip.IN_USE)
                except PysarCoreError as error:
                    outcome = Outcome(operation, Skip.FAILED, str(error))

            outcomes.append(outcome)

    return outcomes


class _Missing(Exception):
    def __init__(self, name: str) -> None:
        self.name = name


class _Applying:
    def __init__(self, patch: Patch, target: SoundArchive) -> None:
        self.patch = patch
        self.target = target
        self.adding = {(op.kind, op.name) for op in patch.operations if op.action is Action.ADD}
        self._content: SoundArchive | None = None

    def check(self, operation: Operation) -> Outcome:
        details = operation.details
        if operation.action is Action.DATA:
            return self._check_data(operation)

        if operation.action is Action.ADD:
            taken = self.target.named_in(operation.kind, operation.name) is not None  # type: ignore[arg-type]
            return Outcome(operation, Skip.TAKEN if taken else None)

        item = self._item(operation)
        if item is None:
            return Outcome(operation, Skip.MISSING)

        if operation.action is Action.SET:
            return self._check_settings(operation, item)

        if operation.action is Action.RENAME:
            taken = self.target.named_in(operation.kind, details["to"]) is not None
            return Outcome(operation, Skip.TAKEN if taken else None)

        users = self.target.users(item)
        return Outcome(operation, Skip.IN_USE if users else None)

    def apply(self, operation: Operation, directory: Path) -> Outcome:
        """Apply an operation that check() let through."""
        target, details = self.target, operation.details
        if operation.action is Action.ADD and operation.kind == "players":
            target.add(Player(operation.name, **self._settings(Player, details["settings"])))
        elif operation.action is Action.ADD:
            return self._paste(operation, directory)
        elif operation.action is Action.SET:
            item = self._item(operation)
            target.set(item, **self._settings(type(item), details["settings"]))
        elif operation.action is Action.DATA:
            found = self._original_file(operation)
            assert found is not None
            file, data = found
            original = b"" if "magic" in details else data
            target.replace_file_data(file, deltas.decode(original, self.patch.deltas[details["delta"]]))
        elif operation.action is Action.REMOVE:
            target.remove(self._item(operation))
        else:
            target.rename(self._item(operation), details["to"])

        return Outcome(operation)

    def _check_settings(self, operation: Operation, item: Any) -> Outcome:
        settings = operation.details["settings"]
        if not settings.keys() <= {each.name for each in fields(item)}:
            return Outcome(operation, Skip.OTHER_KIND)

        guard = operation.details.get("file")
        data = file_data(self.target, item.file) if guard is not None and item.file is not None else None
        if guard is not None and not _is_original(data, guard):
            return Outcome(operation, Skip.OTHER_DATA)

        try:
            self._settings(type(item), settings, checking=True)
        except _Missing as missing:
            return Outcome(operation, Skip.NEEDS, missing.name)

        return Outcome(operation)

    def _check_data(self, operation: Operation) -> Outcome:
        found = any(self._resolved(owner) is not None for owner in operation.details["owners"])
        if not found:
            return Outcome(operation, Skip.MISSING)

        return Outcome(operation, None if self._original_file(operation) is not None else Skip.OTHER_DATA)

    def _original_file(self, operation: Operation) -> tuple[StoredFile, bytes] | None:
        """Find the operation's file in the target and its data, if the delta applies to it.

        A replaced file's delta applies to a file of the same format. Another applies to the original it was made from.
        """
        details = operation.details
        for owner in details["owners"]:
            file = self._resolved(owner)
            data = file_data(self.target, file) if file is not None else None
            if file is None or data is None:
                continue
            if data[:MAGIC_SIZE].hex() == details["magic"] if "magic" in details else _is_original(data, details):
                return file, data

        return None

    def _resolved(self, owner: list[Any]) -> StoredFile | None:
        kind, name, path = owner
        value = self.target.named_in(kind, name)
        for step in path:
            if value is None:
                return None
            if isinstance(step, int):
                value = value[step] if isinstance(value, list) and step < len(value) else None
            else:
                value = getattr(value, step, None)

        return value if isinstance(value, StoredFile) else None

    def _paste(self, operation: Operation, directory: Path) -> Outcome:
        details = operation.details
        content = self._content_archive()
        player = self.target.named_in("players", details["player"]) if details["player"] is not None else None
        groups = [group for name in details["groups"] if (group := self.target.named_in("groups", name)) is not None]
        pasted = paste_sound(
            content, content.sounds[details["content"]], self.target, player=player, groups=groups, directory=directory
        )
        return Outcome(operation, notes=tuple(pasted.notes))

    def _content_archive(self) -> SoundArchive:
        if self._content is None:
            opened = open_data(self.patch.content)
            if not isinstance(opened, SoundArchive):
                raise PysarCoreError(f"expected a sound archive as patch content, got {type(opened).__name__}")
            self._content = opened

        return self._content

    def _item(self, operation: Operation) -> Any:
        if operation.kind == "limits":
            return self.target.limits

        return self.target.named_in(operation.kind, operation.name)  # type: ignore[arg-type]

    def _settings(self, kind: type, settings: dict[str, Any], *, checking: bool = False) -> dict[str, Any]:
        hints = _hints(kind)
        return {name: self._decoded(value, hints[name], checking) for name, value in settings.items()}

    def _decoded(self, value: Any, hint: Any, checking: bool) -> Any:
        """Decode a setting with item names in it. Raises _Missing for an item the target doesn't have."""
        kind = _item_type(hint)
        if kind is not None and isinstance(value, dict):
            item = self.target.named_in(list_name(kind), value["name"])
            if item is None and not (checking and (list_name(kind), value["name"]) in self.adding):
                raise _Missing(value["name"])
            return item

        element = _list_element(hint)
        if element is not None and _item_type(element) is not None and isinstance(value, list):
            return [self._decoded(each, element, checking) for each in value]

        return from_json(value, hint, _NO_HANDLES)


_NO_HANDLES = Handles()
_HINTS: dict[type, dict[str, Any]] = {}


def _hints(kind: type) -> dict[str, Any]:
    hints = _HINTS.get(kind)
    if hints is None:
        hints = _HINTS[kind] = typing.get_type_hints(kind)
    return hints


def _options(hint: Any) -> tuple[Any, ...]:
    return typing.get_args(hint) if typing.get_origin(hint) in (typing.Union, types.UnionType) else (hint,)


def _item_type(hint: Any) -> type | None:
    """Find the item type of a hint like Player | None."""
    return next((each for each in _options(hint) if isinstance(each, type) and issubclass(each, ITEM_TYPES)), None)


def _list_element(hint: Any) -> Any:
    """Find the element type of a hint like list[Bank | None] | None."""
    return next((typing.get_args(each)[0] for each in _options(hint) if typing.get_origin(each) is list), None)


def _is_original(data: bytes | None, guard: dict[str, int]) -> bool:
    return data is not None and len(data) == guard["size"] and zlib.crc32(data) == guard["crc"]
