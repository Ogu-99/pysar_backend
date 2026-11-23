"""Record model changes for undo and redo.

History.edit() groups attribute and list changes into one action. Failed blocks roll back their changes.
Nested blocks roll back even when the enclosing block catches the error. Guards can reject steps or the completed edit.
Undo and redo restore accepted states without checking the guard again.

Pending edits keep the committed token and revision. Caches must bypass them while editing is true.
Only changes made through History are recorded.

A step keeps the value it replaced, like the bytes of a file before an import.
The history drops its oldest edits once there are more than its limit, or once
the bytes they keep pass its byte budget.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Protocol

from pysar_core.errors import UnsupportedError

DEFAULT_LIMIT = 1000
# Replaced file data that undo may keep in memory. An imported stream replaces
# 5 to 30 MB, so this is at least 17 of them. Edits of settings keep nothing.
DEFAULT_MAX_BYTES = 512 * 1024 * 1024


class Step(Protocol):
    def undo(self) -> None: ...

    def redo(self) -> None: ...


@dataclass(slots=True)
class SetAttribute:
    target: object
    name: str
    old: Any
    new: Any

    def undo(self) -> None:
        setattr(self.target, self.name, self.old)

    def redo(self) -> None:
        setattr(self.target, self.name, self.new)


@dataclass(slots=True)
class InsertItem:
    items: list[Any]
    index: int
    item: Any

    def undo(self) -> None:
        del self.items[self.index]

    def redo(self) -> None:
        self.items.insert(self.index, self.item)


@dataclass(slots=True)
class RemoveItem:
    items: list[Any]
    index: int
    item: Any

    def undo(self) -> None:
        self.items.insert(self.index, self.item)

    def redo(self) -> None:
        del self.items[self.index]


@dataclass(slots=True)
class ReplaceItem:
    items: list[Any]
    index: int
    old: Any
    new: Any

    def undo(self) -> None:
        self.items[self.index] = self.old

    def redo(self) -> None:
        self.items[self.index] = self.new


class Guard(Protocol):
    """Reject unsafe changes before mutation or before an outer edit commits."""

    def check(self, step: Step) -> None:
        """Raise to reject a step before it changes the model."""
        ...

    def finish(self) -> None:
        """Raise to roll back the completed outer edit."""
        ...

    def abort(self) -> None:
        """Clear validation state after rollback."""
        ...


@dataclass(slots=True)
class Edit:
    description: str
    steps: list[Step] = field(default_factory=list)
    revision: int = 0
    state: object = field(default_factory=object, repr=False)
    # Bytes of replaced data that only undoing this edit needs
    kept_bytes: int = 0

    def undo(self) -> None:
        for step in reversed(self.steps):
            step.undo()

    def redo(self) -> None:
        for step in self.steps:
            step.redo()


class History:
    """Keep undo history and track unsaved changes.

    Recorded steps retain replaced values until those steps are discarded.

    Args:
        limit: Maximum number of edits to retain. None keeps all edits. Zero disables undo.
        max_bytes: Bytes of replaced data that the retained edits may keep.
            The oldest edits are discarded beyond it. The newest edit always
            stays. None sets no budget.
    """

    def __init__(self, limit: int | None = DEFAULT_LIMIT, max_bytes: int | None = DEFAULT_MAX_BYTES) -> None:
        if limit is not None and limit < 0:
            raise ValueError(f"history limit must be nonnegative or None, got {limit!r}")

        if max_bytes is not None and max_bytes < 0:
            raise ValueError(f"history byte budget must be nonnegative or None, got {max_bytes!r}")

        self.limit = limit
        self.max_bytes = max_bytes
        self._trimmed = False
        self._undo: list[Edit] = []
        self._redo: list[Edit] = []
        self._open: Edit | None = None
        self._base = object()
        self._saved = self._base
        self._base_revision = 0
        self._last_revision = 0
        self._guard: Guard | None = None
        self.refusal: str | None = None

    @property
    def guard(self) -> Guard | None:
        """Return the edit validator. None accepts every change."""
        return self._guard

    @guard.setter
    def guard(self, guard: Guard | None) -> None:
        if self._open is not None:
            raise RuntimeError("cannot change the guard during an active edit")

        self._guard = guard

    @property
    def trimmed(self) -> bool:
        """Whether edits were discarded since the history began or was cleared.

        The oldest edit that can be undone then isn't the first one made.
        """
        return self._trimmed

    @property
    def can_undo(self) -> bool:
        return bool(self._undo)

    @property
    def can_redo(self) -> bool:
        return bool(self._redo)

    @property
    def undo_description(self) -> str | None:
        return self._undo[-1].description if self._undo else None

    @property
    def redo_description(self) -> str | None:
        return self._redo[-1].description if self._redo else None

    @property
    def is_modified(self) -> bool:
        """Include pending changes when checking for unsaved edits."""
        pending = self._open is not None and bool(self._open.steps)
        return pending or self.state is not self._saved

    def mark_saved(self) -> None:
        """Use the current committed state as the saved state."""
        if self.editing:
            raise RuntimeError("cannot mark history as saved during an active edit")

        self._saved = self.state

    def mark_unsaved(self) -> None:
        """Count the current state as unsaved, like an archive rebuilt from unsaved work.

        No state the history can reach is the saved one until the next mark_saved().
        """
        self._saved = object()

    @property
    def state(self) -> object:
        """Return the committed state's token. Undo and redo restore earlier tokens.

        Pending edits do not change this token.
        """
        last = self._last()
        return self._base if last is None else last.state

    @property
    def revision(self) -> int:
        """Return the committed state's number. Undo and redo restore earlier numbers.

        Each new edit gets a distinct number. Pending edits keep the previous revision.
        """
        last = self._last()
        return self._base_revision if last is None else last.revision

    @property
    def editing(self) -> bool:
        return self._open is not None

    def clear(self) -> None:
        """Discard recorded edits and retain the current unsaved status."""
        if self.editing:
            raise RuntimeError("cannot clear history during an active edit")

        modified = self.is_modified
        self._undo.clear()
        self._redo.clear()
        self._trimmed = False
        self._base = object()
        self._base_revision = self._next_revision()
        if not modified:
            self._saved = self._base

    def _last(self) -> Edit | None:
        return self._undo[-1] if self._undo else None

    def _next_revision(self) -> int:
        self._last_revision += 1
        return self._last_revision

    @contextmanager
    def edit(self, description: str) -> Iterator[None]:
        """Record the block as one undoable edit.

        Nested edits join the outermost edit. An exception rolls back the failing block's changes.
        An enclosing block can catch that exception and continue editing.
        """
        if self._open is not None:
            yield from self._nested_edit(self._open)
            return

        current = Edit(description)
        self._open = current
        try:
            yield
            self._finish()
        except BaseException:
            current.undo()
            self._abort()
            raise
        finally:
            self._open = None

        if current.steps:
            self._push(current)

    def _nested_edit(self, outer: Edit) -> Iterator[None]:
        start = len(outer.steps)
        try:
            yield
        except BaseException:
            for step in reversed(outer.steps[start:]):
                step.undo()

            del outer.steps[start:]
            raise

    def _take(self, step: Step, description: str) -> None:
        if self.refusal is not None:
            raise UnsupportedError(self.refusal)

        if self._open is not None:
            if self._guard is not None:
                self._guard.check(step)

            step.redo()
            self._open.steps.append(step)
            return

        with self.edit(description):
            self._take(step, description)

    def _finish(self) -> None:
        if self._guard is not None:
            self._guard.finish()

    def _abort(self) -> None:
        if self._guard is not None:
            self._guard.abort()

    def _push(self, edit: Edit) -> None:
        edit.revision = self._next_revision()
        edit.kept_bytes = sum(_kept_bytes(step) for step in edit.steps)
        self._undo.append(edit)
        self._redo.clear()
        discarded = self._too_many()
        if not discarded:
            return

        last_discarded = self._undo[discarded - 1]
        self._base = last_discarded.state
        self._base_revision = last_discarded.revision
        self._trimmed = True
        del self._undo[:discarded]

    def _too_many(self) -> int:
        """Return how many of the oldest edits are over the limit or the byte budget."""
        edits = self._undo
        discarded = 0
        if self.limit is not None:
            discarded = max(0, len(edits) - self.limit)

        if self.max_bytes is None:
            return discarded

        kept = sum(edit.kept_bytes for edit in edits[discarded:])
        # The newest edit stays undoable however much it keeps.
        while kept > self.max_bytes and discarded < len(edits) - 1:
            kept -= edits[discarded].kept_bytes
            discarded += 1

        return discarded

    def undo(self) -> str | None:
        """Undo the latest edit. Return its description or None if history is empty."""
        if self._open is not None:
            raise RuntimeError("cannot undo during an active edit")

        if not self._undo:
            return None

        edit = self._undo.pop()
        edit.undo()
        self._redo.append(edit)
        return edit.description

    def redo(self) -> str | None:
        """Restore the last undone edit. Return its description or None if there is no redo."""
        if self._open is not None:
            raise RuntimeError("cannot redo during an active edit")

        if not self._redo:
            return None

        edit = self._redo.pop()
        edit.redo()
        self._undo.append(edit)
        return edit.description

    def set(self, target: object, name: str, value: Any) -> None:
        """Change an existing attribute and record its previous value.

        Assigning an unchanged value records no edit and preserves redo history.
        """
        # Read before writing to reject misspelled attribute names.
        old = getattr(target, name)
        if unchanged(old, value):
            return

        description = f"Change {name.replace('_', ' ')}"
        self._take(SetAttribute(target, name, old, value), description)

    def insert(self, items: list[Any], index: int, item: Any) -> None:
        """Insert before index. Accept positions from 0 through len(items)."""
        if not 0 <= index <= len(items):
            raise IndexError(f"insertion index {index!r} is outside 0 through {len(items)}")

        self._take(InsertItem(items, index, item), "Add item")

    def append(self, items: list[Any], item: Any) -> None:
        self.insert(items, len(items), item)

    def replace(self, items: list[Any], index: int, item: Any) -> None:
        index = _positive_index(items, index)
        old = items[index]
        if old is item:
            return

        self._take(ReplaceItem(items, index, old, item), "Replace item")

    def delete(self, items: list[Any], index: int) -> None:
        """Remove by index. Use remove() when the item's identity matters."""
        index = _positive_index(items, index)
        self._take(RemoveItem(items, index, items[index]), "Remove item")

    def remove(self, items: list[Any], item: Any) -> int:
        """Remove by identity and return the original index."""
        index = next((i for i, existing in enumerate(items) if existing is item), None)
        if index is None:
            raise ValueError(f"item {item!r} is not in the list")

        self._take(RemoveItem(items, index, item), "Remove item")
        return index


def _kept_bytes(step: Step) -> int:
    # What a step replaced or removed says how many bytes it holds on its own
    # (StoredFile.kept_bytes). Other values count as nothing.
    if isinstance(step, SetAttribute | ReplaceItem):
        replaced = step.old
    elif isinstance(step, RemoveItem):
        replaced = step.item
    else:
        return 0

    kept: int = getattr(replaced, "kept_bytes", 0)
    return kept


# Model objects must retain their identities even when their fields match. These scalar values can be exchanged.
_VALUE_TYPES = (str, int, float, bool, bytes, type(None))


def unchanged(old: object, new: object) -> bool:
    """Compare scalar values recursively. Compare model objects by identity."""
    if old is new:
        return True

    if type(old) is not type(new):
        return False

    if isinstance(old, _VALUE_TYPES):
        return old == new

    if isinstance(old, list | tuple) and isinstance(new, list | tuple):
        if len(old) != len(new):
            return False

        return all(unchanged(a, b) for a, b in zip(old, new, strict=True))

    return False


def _positive_index(items: list[Any], index: int) -> int:
    # Resolve negative indexes before later edits can change the list length.
    return range(len(items))[index]
