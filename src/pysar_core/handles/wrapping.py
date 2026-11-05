"""Wrap model objects with undoable attribute access.

Handle reads from its target and routes assignments through the archive. Registered model items receive typed handles.
Other dataclass instances become Part objects. Lists become tuples to prevent direct list edits through a handle.

Handle subclasses use slots. Initialize their own state with object.__setattr__() to avoid creating archive edits.
"""

from collections.abc import Callable, Iterable
from dataclasses import fields, is_dataclass
from typing import TYPE_CHECKING, Any, Generic, Self, TypeVar, overload

if TYPE_CHECKING:
    from pysar_core.handles.archive import Archive


_HANDLES: dict[type, Callable[["Archive", Any], "Handle"]] = {}

Value = TypeVar("Value")


class Handle:
    """Reference a model object without copying its settings."""

    __slots__ = ("_archive", "_target")

    def __init__(self, archive: "Archive", target: Any) -> None:
        object.__setattr__(self, "_archive", archive)
        object.__setattr__(self, "_target", target)

    @property
    def archive(self) -> "Archive":
        archive: Archive = self._archive
        return archive

    def edit(self, **values: Any) -> None:
        """Apply all supplied settings as one undoable edit."""
        target = self._target
        unwrapped = {name: _unwrapped(value, getattr(target, name, None)) for name, value in values.items()}
        self.archive.model.set(target, **unwrapped)

    def __getattr__(self, name: str) -> Any:

        # Copy and pickle probe private names before the target slots may exist.
        if name.startswith("_"):
            raise AttributeError(f"handle has no private attribute {name!r}")

        return self._setting(name)

    def _setting(self, name: str) -> Any:
        return wrap(self.archive, getattr(self._target, name))

    def __setattr__(self, name: str, value: Any) -> None:
        self.edit(**{name: value})

    def __dir__(self) -> list[str]:
        return sorted({*super().__dir__(), *settings_of(self._target)})

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Handle) and other._target is self._target

    def __hash__(self) -> int:
        return id(self._target)

    def __repr__(self) -> str:
        name = getattr(self._target, "name", None)
        kind = type(self).__name__
        return f"<{kind} {name!r}>" if name else f"<{kind}>"


class Setting(Generic[Value]):
    """Describe a typed handle attribute whose assignments create model edits."""

    name: str

    def __set_name__(self, owner: type, name: str) -> None:
        self.name = name

    @overload
    def __get__(self, handle: None, owner: type) -> Self: ...

    @overload
    def __get__(self, handle: Handle, owner: type) -> Value: ...

    def __get__(self, handle: Handle | None, owner: type) -> Self | Value:
        if handle is None:
            return self

        value: Value = handle._setting(self.name)
        return value

    def __set__(self, handle: Handle, value: Value) -> None:
        handle.edit(**{self.name: value})


class Part(Handle):
    """Expose an embedded model object through undoable settings."""

    __slots__ = ()

    @property
    def target(self) -> Any:
        return self._target

    def __repr__(self) -> str:
        return f"<Part {self._target!r}>"


def register(kind: type, handle: Callable[["Archive", Any], Handle]) -> None:
    _HANDLES[kind] = handle


def wrap(archive: "Archive", value: Any) -> Any:
    """Wrap registered items and dataclasses for archive access.

    Sequences become tuples. Dictionaries and sets are returned unchanged. Mutating those collections bypasses history.
    """
    for kind in type(value).__mro__:
        handle = _HANDLES.get(kind)
        if handle is not None:
            return handle(archive, value)

    if isinstance(value, list | tuple):
        return tuple(wrap(archive, each) for each in value)

    if is_dataclass(value) and not isinstance(value, type):
        return Part(archive, value)

    return value


def handles(archive: "Archive", items: Iterable[Any]) -> tuple[Any, ...]:
    return tuple(wrap(archive, each) for each in items)


def unwrap(value: Any) -> Any:
    if isinstance(value, Handle):
        return value._target

    if isinstance(value, list):
        return [unwrap(each) for each in value]

    if isinstance(value, tuple):
        return tuple(unwrap(each) for each in value)

    return value


def settings_of(target: object) -> list[str]:
    """Return dataclass fields or public slot names exposed as handle settings."""
    if is_dataclass(target):
        return [each.name for each in fields(target)]

    slots = []
    for kind in (target if isinstance(target, type) else type(target)).__mro__:
        found = getattr(kind, "__slots__", ())
        slots += [found] if isinstance(found, str) else list(found)

    return [name for name in slots if not name.startswith("_")]


def _unwrapped(value: Any, current: Any) -> Any:
    data = unwrap(value)
    if isinstance(current, list) and isinstance(data, tuple):
        return list(data)

    return data
