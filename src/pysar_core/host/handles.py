"""Assign stable numeric references to objects exposed over JSON.

Handles keeps objects alive until their owner is forgotten. Removing an archive item does not remove its reference:
undo can restore the same object. Background jobs can register references through the same locked registry.
"""

import threading
from typing import TypeVar

from pysar_core.errors import NotFoundError

T = TypeVar("T")


class Handles:
    """Retain objects and allocate monotonic handle numbers."""

    def __init__(self) -> None:
        self._objects: dict[int, object] = {}

        self._numbers: dict[int, int] = {}
        self._owners: dict[int, object] = {}
        self._next = 1

        self._lock = threading.Lock()

    def number(self, item: object, owner: object = None) -> int:
        """Return an object's existing number or allocate one.

        Args:
            owner: Object whose removal invalidates this reference. None leaves it unowned.
        """
        with self._lock:
            number = self._numbers.get(id(item))
            if number is None:
                number = self._next
                self._next += 1
                self._objects[number] = item
                self._numbers[id(item)] = number
                if owner is not None:
                    self._owners[number] = owner

            return number

    def find(self, number: object, kind: type[T]) -> T:
        with self._lock:
            item = self._objects.get(number) if type(number) is int else None
        if item is None or not isinstance(item, kind):
            raise NotFoundError(f"no {kind.__name__} with handle {number!r}")

        return item

    def owner(self, number: int) -> object:
        with self._lock:
            return self._owners.get(number)

    def forget(self, owner: object) -> None:
        """Forget an object and all references registered directly under it."""
        with self._lock:
            numbers = [
                number for number, item in self._objects.items() if item is owner or self._owners.get(number) is owner
            ]
            for number in numbers:
                item = self._objects.pop(number)
                self._numbers.pop(id(item), None)
                self._owners.pop(number, None)

    def clear(self) -> None:
        """Release all references without reusing their numbers."""
        with self._lock:
            self._objects.clear()
            self._numbers.clear()
            self._owners.clear()
