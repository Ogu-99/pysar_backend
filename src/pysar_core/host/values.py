"""Convert host JSON values to typed library values and back.

from_json() validates method arguments and dataclass fields against their annotations. to_json() references archive
objects by handle. Other dataclasses become field mappings. Ranges use an inclusive start and exclusive end.
"""

import dataclasses
import enum
import math
import types
import typing
from pathlib import Path
from typing import Any

from pysar_core.errors import ArgumentError, NotFoundError
from pysar_core.handles.wrapping import Handle, unwrap
from pysar_core.host.handles import Handles
from pysar_core.model.files import StoredFile
from pysar_core.model.items import Bank, Group, Player, Sound, SoundSet

REFERENCED = (Sound, SoundSet, Bank, Player, Group, StoredFile)


JSON = Any


def to_json(value: Any, handles: Handles, owner: object = None) -> Any:
    """Serialize library values and register archive objects by reference."""
    if isinstance(value, Handle):
        value = unwrap(value)

    if value is None or isinstance(value, bool | str):
        return value

    if isinstance(value, enum.Enum):
        return value.value

    if isinstance(value, int | float):
        return value

    if isinstance(value, REFERENCED):
        return reference(value, handles, owner)

    if isinstance(value, range):
        return [value.start, value.stop]

    if isinstance(value, list | tuple):
        return [to_json(each, handles, owner) for each in value]

    if isinstance(value, dict):
        return {str(key): to_json(each, handles, owner) for key, each in value.items()}

    if isinstance(value, Path):
        return str(value)

    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return settings_to_json(value, handles, owner)

    raise TypeError(f"cannot serialize {type(value).__name__} as JSON")


def settings_to_json(value: Any, handles: Handles, owner: object = None) -> Any:
    return {field.name: to_json(getattr(value, field.name), handles, owner) for field in dataclasses.fields(value)}


def reference(item: object, handles: Handles, owner: object = None) -> dict[str, Any]:
    return {"handle": handles.number(item, owner), "kind": type(item).__name__, "name": getattr(item, "name", None)}


def from_json(value: Any, hint: Any, handles: Handles) -> Any:
    """Decode a value using its declared type.

    Raises:
        ArgumentError: If the value does not match the annotation.
        NotFoundError: If a referenced object is absent or has the wrong kind.
    """
    origin = typing.get_origin(hint)
    arguments = typing.get_args(hint)
    if hint is Any:
        return value

    if origin is typing.Union or origin is types.UnionType:
        return _union_from_json(value, arguments, handles)

    if origin is list:
        return [from_json(each, arguments[0], handles) for each in _list(value)]

    if origin is tuple:
        items = _list(value)
        if len(arguments) == 2 and arguments[1] is Ellipsis:
            return tuple(from_json(each, arguments[0], handles) for each in items)

        if len(items) != len(arguments):
            raise ArgumentError(f"expected {len(arguments)} tuple entries, got {value!r}")

        return tuple(from_json(each, argument, handles) for each, argument in zip(items, arguments, strict=True))

    if hint is range:
        bounds = [_plain(each, int) for each in _list(value)]
        if len(bounds) != 2:
            raise ArgumentError(f"expected two range bounds, got {value!r}")

        return range(*bounds)

    if isinstance(hint, type) and issubclass(hint, REFERENCED):
        number = value.get("handle") if isinstance(value, dict) else value
        return handles.find(number, hint)

    if isinstance(hint, type) and issubclass(hint, enum.Enum):
        if isinstance(value, bool) and issubclass(hint, int):
            raise ArgumentError(f"expected an integer {hint.__name__} value, got {value!r}")
        try:
            return hint(value)
        except ValueError as error:
            names = " or ".join(repr(each.value) for each in hint)
            raise ArgumentError(f"expected {hint.__name__} value {names}, got {value!r}") from error

    if isinstance(hint, type) and dataclasses.is_dataclass(hint):
        return _dataclass_from_json(value, hint, handles)

    return _plain(value, hint)


def settings_from_json(values: Any, kind: type, handles: Handles) -> dict[str, Any]:
    """Validate a dataclass field mapping. Omitted fields retain their constructor defaults."""
    if not isinstance(values, dict):
        raise ArgumentError(f"expected a {kind.__name__} settings object, got {values!r}")

    hints = typing.get_type_hints(kind)
    names = {field.name for field in dataclasses.fields(kind)}
    unknown = values.keys() - names
    if unknown:
        raise ArgumentError(f"unknown {kind.__name__} settings: {' or '.join(sorted(unknown))}")

    return {name: from_json(value, hints[name], handles) for name, value in values.items()}


def _union_from_json(value: Any, arguments: tuple[Any, ...], handles: Handles) -> Any:
    if value is None and types.NoneType in arguments:
        return None

    options = [argument for argument in arguments if argument is not types.NoneType]
    for option in options:
        try:
            return from_json(value, option, handles)
        except (ArgumentError, NotFoundError):
            continue

    raise ArgumentError(f"expected {' or '.join(map(str, options))}, got {value!r}")


def _dataclass_from_json(value: Any, kind: type, handles: Handles) -> Any:
    settings = settings_from_json(value, kind, handles)
    missing = [
        field.name
        for field in dataclasses.fields(kind)
        if field.init
        and field.default is dataclasses.MISSING
        and field.default_factory is dataclasses.MISSING
        and field.name not in settings
    ]
    if missing:
        raise ArgumentError(f"missing {kind.__name__} settings: {' or '.join(missing)}")
    return kind(**settings)


def _plain(value: Any, hint: Any) -> Any:
    if hint is float and isinstance(value, int | float) and not isinstance(value, bool):
        try:
            number = float(value)
        except OverflowError as error:
            raise ArgumentError(f"expected a finite float, got {value!r}") from error
        if not math.isfinite(number):
            raise ArgumentError(f"expected a finite float, got {value!r}")
        return number

    if hint in (int, str, bool) and type(value) is hint:
        return value

    raise ArgumentError(f"expected {getattr(hint, '__name__', hint)}, got {value!r}")


def _list(value: Any) -> list[Any]:
    if not isinstance(value, list):
        raise ArgumentError(f"expected a list, got {value!r}")

    return value
