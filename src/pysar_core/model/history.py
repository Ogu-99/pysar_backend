"""Record archive edits as reversible transactions.

History.edit() groups attribute and list changes into one undoable action.
Failed blocks roll back including nested blocks whose exceptions the caller
handles. Guards inspect each step and can reject the completed outer edit.
Undo and redo restore previously accepted states without consulting the guard.

State tokens and revision numbers identify committed states for caches. They
stay unchanged during an edit, so caches must bypass them while editing is
true. Only changes made through History are recorded.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Protocol

from pysar_core.errors import UnsupportedError

DEFAULT_LIMIT = 1000


class Step(Protocol):
    """A single recorded change."""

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
    """Validate steps before mutation and accept or reject the outer edit."""

    def check(self, step: Step) -> None:
        """Inspect a step before mutation, raising to reject it."""
        ...

    def finish(self) -> None:
        """Validate the completed outer edit, raising to roll it back."""
        ...

    def abort(self) -> None:
        """Discard validation state after an outer edit is rolled back."""
        ...


@dataclass(slots=True)
class Edit:
    """One undoable action, as the user sees it."""

    description: str
    steps: list[Step] = field(default_factory=list)
    revision: int = 0
    state: object = field(default_factory=object, repr=False)

    def undo(self) -> None:
        for step in reversed(self.steps):
            step.undo()

    def redo(self) -> None:
        for step in self.steps:
            step.redo()


class History:
    """Keep reversible edits and track changes since mark_saved().

    The limit counts edits, not bytes. Recorded steps retain the values they
    replaced until discarded. None keeps every edit and zero disables undo.
    """

    def __init__(self, limit: int | None = DEFAULT_LIMIT) -> None:
        if limit is not None and limit < 0:
            raise ValueError("The history limit must be nonnegative or None.")

        self.limit = limit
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
        """The validator for edits, or None to accept all changes."""
        return self._guard

    @guard.setter
    def guard(self, guard: Guard | None) -> None:
        if self._open is not None:
            raise RuntimeError("Cannot change the guard during an active edit.")

        self._guard = guard

    @property
    def can_undo(self) -> bool:
        return bool(self._undo)

    @property
    def can_redo(self) -> bool:
        return bool(self._redo)

    @property
    def undo_description(self) -> str | None:
        """The description of the edit undo() would undo."""
        return self._undo[-1].description if self._undo else None

    @property
    def redo_description(self) -> str | None:
        """The description of the edit redo() would redo."""
        return self._redo[-1].description if self._redo else None

    @property
    def is_modified(self) -> bool:
        """Whether the edits differ from those when mark_saved() was called."""
        pending = self._open is not None and bool(self._open.steps)
        return pending or self.state is not self._saved

    def mark_saved(self) -> None:
        """Take note that the archive was saved with the edits as they are."""
        if self.editing:
            raise RuntimeError("Cannot mark history as saved during an active edit.")

        self._saved = self.state

    @property
    def state(self) -> object:
        """The committed state's identity token, restored by undo and redo.

        Pending changes within an edit do not change the token.
        """
        last = self._last()
        return self._base if last is None else last.state

    @property
    def revision(self) -> int:
        """A committed state's number, restored by undo and redo.

        New edits receive distinct numbers. Pending changes within an edit
        do not change the revision.
        """
        last = self._last()
        return self._base_revision if last is None else last.revision

    @property
    def editing(self) -> bool:
        """Whether an edit is in progress."""
        return self._open is not None

    def clear(self) -> None:
        """Discard undo and redo without changing the unsaved status."""
        if self.editing:
            raise RuntimeError("Cannot clear history during an active edit.")

        modified = self.is_modified
        self._undo.clear()
        self._redo.clear()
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
        """Group everything recorded inside the block into one undoable edit.

        Nested edits become part of the outermost one. If the block raises,
        its steps are reverted, also when it's nested and the outer block goes
        on.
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
        self._undo.append(edit)
        self._redo.clear()
        if self.limit is not None and len(self._undo) > self.limit:
            discarded = len(self._undo) - self.limit
            last_discarded = self._undo[discarded - 1]
            self._base = last_discarded.state
            self._base_revision = last_discarded.revision
            del self._undo[:discarded]

    def undo(self) -> str | None:
        """Undo the last edit and return its description.

        Returns None if there is nothing to undo.
        """
        if self._open is not None:
            raise RuntimeError("Cannot undo during an active edit.")

        if not self._undo:
            return None

        edit = self._undo.pop()
        edit.undo()
        self._redo.append(edit)
        return edit.description

    def redo(self) -> str | None:
        """Redo the last undone edit and return its description.

        Returns None if there is nothing to redo.
        """
        if self._open is not None:
            raise RuntimeError("Cannot redo during an active edit.")

        if not self._redo:
            return None

        edit = self._redo.pop()
        edit.redo()
        self._undo.append(edit)
        return edit.description

    def set(self, target: object, name: str, value: Any) -> None:
        """Set an attribute that exists already.

        Setting the value an attribute has already records nothing, so it
        doesn't cost the redo history.
        """
        # Reading first makes a typo raise instead of creating an attribute
        old = getattr(target, name)
        if unchanged(old, value):
            return

        description = f"Change {name.replace('_', ' ')}"
        self._take(SetAttribute(target, name, old, value), description)

    def insert(self, items: list[Any], index: int, item: Any) -> None:
        """Insert an item before index.

        Unlike list.insert(), the index has to be between 0 and len(items).
        """
        if not 0 <= index <= len(items):
            raise IndexError(f"Cannot insert at index {index} of a list with {len(items)} items.")

        self._take(InsertItem(items, index, item), "Add item")

    def append(self, items: list[Any], item: Any) -> None:
        """Add an item to the end of a list."""
        self.insert(items, len(items), item)

    def replace(self, items: list[Any], index: int, item: Any) -> None:
        """Replace the item at an index."""
        index = _positive_index(items, index)
        old = items[index]
        if old is item:
            return

        self._take(ReplaceItem(items, index, old, item), "Replace item")

    def delete(self, items: list[Any], index: int) -> None:
        """Remove the item at an index.

        This is for lists whose items can't be told apart by identity, like
        bytes. Otherwise, use remove().
        """
        index = _positive_index(items, index)
        self._take(RemoveItem(items, index, items[index]), "Remove item")

    def remove(self, items: list[Any], item: Any) -> int:
        """Remove an item, compared by identity, and return its index."""
        index = next((i for i, existing in enumerate(items) if existing is item), None)
        if index is None:
            raise ValueError("Cannot remove an item that is not in the list.")

        self._take(RemoveItem(items, index, item), "Remove item")
        return index


# Values of these types are interchangeable when they're equal. Everything
# else, like items and parsed file contents, is compared by identity: two equal
# sounds are still two sounds.
_VALUE_TYPES = (str, int, float, bool, bytes, type(None))


def unchanged(old: object, new: object) -> bool:
    """Return whether setting new in place of old changes nothing."""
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
    # Undo needs the original position even if later steps change the length.
    return range(len(items))[index]
