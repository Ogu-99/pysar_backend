"""Read Alto BGM graphs and select their initial recording layers.

Catalog validates property values and follows transitions until playback or a timed wait begins. Runtime handles later
transitions. Unsupported graph behavior is reported instead of choosing a speculative branch.
"""

import math
import random
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TypeAlias, TypeGuard, cast

from pysar_core.binary import Buffer
from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.formats import byml, zstd
from pysar_core.game_audio.alto.conditions import Expression, Scalar, read_condition

Settings: TypeAlias = dict[str, byml.Value]
_PROPERTY_DEFAULTS: dict[str, Scalar] = {"Int": 0, "Float": 0.0, "String": "", "Bool": False}


@dataclass(frozen=True, slots=True)
class Property:
    """A BGM property. kind may be a type the runtime doesn't interpret, like BeatUnits.

    name is None until a game file that names it is found (property_names() in structure.py).
    """

    id: str
    name_hash: int
    kind: str
    initial: Scalar
    name: str | None = None


@dataclass(frozen=True, slots=True)
class Transition:
    destination: str
    kind: str
    condition: Expression | None
    settings: Settings


@dataclass(frozen=True, slots=True)
class Node:
    id: str
    kind: str
    asset_key: str | None
    transitions: tuple[Transition, ...]
    settings: Settings


@dataclass(frozen=True, slots=True)
class Event:
    name: str
    user_name: str
    nodes: tuple[Node, ...]
    properties: tuple[Property, ...]
    settings: Settings


@dataclass(frozen=True, slots=True)
class Asset:
    node_id: str
    key: str
    volume: float
    track_volumes: tuple[Scalar, ...]


@dataclass(frozen=True, slots=True)
class Selection:
    assets: tuple[Asset, ...]
    waiting: tuple[str, ...]
    problems: tuple[str, ...]
    properties: dict[str, Scalar]


@dataclass(frozen=True, slots=True)
class Catalog:
    events: dict[str, Event]
    global_properties: tuple[Property, ...]
    settings: Settings

    def select(self, name: str, properties: Mapping[str, Scalar] | None = None, *, seed: int = 0) -> Selection:
        event = self.events[name]
        definitions = (*self.global_properties, *event.properties)
        return _select(event, self.property_values(name, properties), definitions, seed)

    def property_values(self, name: str, properties: Mapping[str, Scalar] | None = None) -> dict[str, Scalar]:
        """Merge validated overrides into the event's global and local property defaults."""
        definitions = (*self.global_properties, *self.events[name].properties)
        values = {definition.id: _property_value(definition.initial, definition) for definition in definitions}

        if properties is None:
            return values

        unknown = properties.keys() - values.keys()
        if unknown:
            raise ValueError(f"unknown audio properties: {sorted(unknown)!r}")

        for definition in definitions:
            if definition.id in properties:
                values[definition.id] = _property_value(properties[definition.id], definition)

        return values


def _property_value(value: byml.Value, definition: Property) -> Scalar:
    kind = definition.kind
    valid = (
        (kind == "String" and isinstance(value, str))
        or (kind == "Bool" and isinstance(value, bool))
        or (kind == "Int" and type(value) is int)
        or (kind == "Float" and is_finite_number(value))
        or (kind not in _PROPERTY_DEFAULTS and _same_kind(value, definition.initial))
    )

    if not valid or (isinstance(value, float) and not math.isfinite(value)):
        expected = f"finite {kind}" if kind in ("Int", "Float") else kind
        raise ValueError(f"property {definition.id!r} requires a {expected} value, got {value!r}")

    return cast(Scalar, value)


def _same_kind(value: byml.Value, initial: Scalar) -> bool:
    """Whether a value of an unknown property type matches its initializer: a number, text or a boolean."""
    if isinstance(initial, bool) or isinstance(value, bool):
        return isinstance(initial, bool) and isinstance(value, bool)
    if isinstance(initial, str):
        return isinstance(value, str)
    return is_finite_number(value)


def is_finite_number(value: object) -> TypeGuard[int | float]:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _mapping(value: byml.Value, name: str) -> Settings:
    if not isinstance(value, dict):
        raise FormatError(f"{name.lower()} must be a dictionary, got {type(value).__name__!r}")
    return value


def _array(value: byml.Value, name: str) -> list[byml.Value]:
    if not isinstance(value, list):
        raise FormatError(f"{name.lower()} must be an array, got {type(value).__name__!r}")
    return value


def _text(value: byml.Value, name: str) -> str:
    if not isinstance(value, str):
        raise FormatError(f"{name.lower()} must be a string, got {value!r}")
    return value


def _properties(value: byml.Value, prefix: str) -> tuple[Property, ...]:
    found = []
    for index, raw in enumerate(_array(value, "Properties")):
        item = _mapping(raw, "Property")
        kind = _text(item.get("Type"), "Property type")
        name_hash = item.get("NameHash")
        if type(name_hash) is not int:
            raise FormatError(f"property {prefix + str(index)!r} requires an integer name hash, got {name_hash!r}")

        if kind in _PROPERTY_DEFAULTS:
            default = _PROPERTY_DEFAULTS[kind]
        else:
            # Unknown types keep their initializer. A missing or non-scalar one counts as 0.
            raw_initial = item.get("InitializeValue")
            default = raw_initial if isinstance(raw_initial, (str, bool)) or is_finite_number(raw_initial) else 0
        definition = Property(f"{prefix}{index}", name_hash, kind, default)

        try:
            initial = _property_value(item.get("InitializeValue", definition.initial), definition)
        except ValueError as error:
            raise FormatError(f"property {definition.id!r} has an invalid {kind!r} initializer") from error

        found.append(Property(definition.id, name_hash, kind, initial))
    return tuple(found)


def read_bgm(data: Buffer) -> Catalog:
    """Read version 3 BGM graphs from BYML with optional Zstandard compression."""
    if zstd.is_zstd(data):
        data = zstd.decompress(data)

    root = _mapping(byml.read(data).root, "BGM catalog")
    version = root.get("Version")

    if type(version) is not int:
        raise FormatError(f"catalog BGM version must be an integer, got {version!r}")

    if version != 3:
        raise UnsupportedError(f"unsupported Alto BGM version {version!r}")

    events = {name: _read_event(name, raw) for name, raw in _mapping(root.get("BGM"), "BGM events").items()}

    return Catalog(events, _properties(root.get("GlobalProperty", []), "$"), root)


def _read_event(name: str, raw: byml.Value) -> Event:
    item = _mapping(raw, f"Event {name!r}")
    nodes = tuple(_read_node(raw) for raw in _array(item.get("Node"), "Event nodes"))

    if sum(node.kind == "Start" for node in nodes) != 1:
        raise FormatError(f"event {name!r} must have exactly one Start node")

    ids = {node.id for node in nodes}
    if len(ids) != len(nodes):
        raise FormatError(f"event {name!r} has duplicate node IDs")

    for node in nodes:
        for transition in node.transitions:
            if transition.destination not in ids:
                raise FormatError(f"event {name!r} refers to missing node {transition.destination!r}")

    return Event(
        name, _text(item.get("SLinkUserName"), "SLink user"), nodes, _properties(item.get("Property", []), "%"), item
    )


def _read_node(raw: byml.Value) -> Node:
    node = _mapping(raw, "Event node")
    transitions = tuple(_read_transition(raw) for raw in _array(node.get("Transition", []), "Transitions"))

    name = _text(node.get("Name"), "Node name")
    kind = _text(node.get("Type"), "Node type")
    key = node.get("Key")

    if key is None and kind == "Asset":
        raise FormatError(f"asset node {name!r} has no SLink key")

    return Node(name, kind, _text(key, "Asset key") if key is not None else None, transitions, node)


def _read_transition(raw: byml.Value) -> Transition:
    transition = _mapping(raw, "Transition")
    condition = transition.get("ConditionBin")

    if condition is not None and not isinstance(condition, byml.Binary):
        raise FormatError(f"transition condition must contain binary C1 data, got {type(condition).__name__!r}")

    return Transition(
        _text(transition.get("DestinationNode"), "Destination"),
        _text(transition.get("Type"), "Transition type"),
        read_condition(condition.data) if condition is not None else None,
        transition,
    )


def _select(event: Event, values: dict[str, Scalar], properties: tuple[Property, ...], seed: int) -> Selection:
    nodes = {node.id: node for node in event.nodes}
    pending = deque(node.id for node in event.nodes if node.kind == "Start")
    definitions = {definition.id: definition for definition in properties}

    assets: list[Asset] = []
    waiting: list[str] = []
    problems: list[str] = []
    visited: set[str] = set()

    rng = random.Random(seed)
    while pending:
        node = nodes[pending.popleft()]
        if node.id in visited:
            problems.append(f"initial selection reaches node {node.id!r} repeatedly")
            continue

        visited.add(node.id)
        try:
            if node.kind == "Asset":
                assets.append(_select_asset(node, values))
                continue
            if node.kind in ("WriteProperty", "IncrementProperty"):
                _write_property(node, values, definitions)
            elif node.kind not in ("Start", "Fork", "Switch", "Wait", "Random"):
                raise UnsupportedError(f"node {node.id!r} has unsupported type {node.kind!r}")
        except UnsupportedError as error:
            problems.append(str(error))
            continue

        eligible = _initial_transitions(node, values, waiting, problems)
        if node.kind == "Random" and eligible:
            eligible = [_random_transition(eligible, rng)]
        pending.extend(edge.destination for edge in eligible)

    return Selection(tuple(assets), tuple(dict.fromkeys(waiting)), tuple(dict.fromkeys(problems)), values)


def _select_asset(node: Node, values: Mapping[str, Scalar]) -> Asset:
    if node.asset_key is None:
        raise FormatError(f"asset node {node.id!r} has no SLink key")

    volume = node.settings.get("NodeVolume", 1.0)
    if isinstance(volume, str):
        volume = values.get(volume)
    if not is_finite_number(volume):
        raise UnsupportedError(f"asset {node.asset_key!r} needs a finite numeric volume, got {volume!r}")

    raw_volumes = node.settings.get("Volume", [])
    if not isinstance(raw_volumes, list):
        raise FormatError(f"asset {node.asset_key!r} has invalid track volumes: expected an array")
    track_volumes: list[Scalar] = []
    for index, value in enumerate(raw_volumes):
        if not isinstance(value, str) and not is_finite_number(value):
            raise FormatError(f"asset {node.asset_key!r} has invalid track volumes: track {index} has value {value!r}")
        track_volumes.append(value)

    return Asset(node.id, node.asset_key, float(volume), tuple(track_volumes))


def _write_property(node: Node, values: dict[str, Scalar], definitions: Mapping[str, Property]) -> None:
    target = _text(node.settings.get("TargetProperty"), "Target property")
    if target not in values:
        raise UnsupportedError(f"node {node.id!r} needs property {target!r}")

    if node.kind == "IncrementProperty":
        current = values[target]
        if not is_finite_number(current):
            raise UnsupportedError(f"node {node.id!r} cannot increment nonnumeric property {target!r}: {current!r}")
        value: byml.Value = current + 1
    else:
        value = node.settings.get("Value")
    try:
        values[target] = _property_value(value, definitions[target])
    except ValueError as error:
        raise FormatError(f"node {node.id!r} cannot write property {target!r} with value {value!r}") from error


def _initial_transitions(
    node: Node, values: Mapping[str, Scalar], waiting: list[str], problems: list[str]
) -> list[Transition]:
    eligible = []
    for edge in node.transitions:
        if edge.kind != "Playing":
            continue
        try:
            if node.kind != "Start" and edge.condition is not None and not edge.condition.evaluate(values):
                continue
        except UnsupportedError as error:
            problems.append(f"node {node.id!r}: {error}")
            continue

        if node.kind != "Start" and edge.settings.get("TimeFulfillCondition") is not None:
            waiting.append(node.id)
            continue

        eligible.append(edge)
        if node.kind in ("Switch", "Start", "WriteProperty", "IncrementProperty"):
            break

    if node.kind == "Wait" and not eligible:
        waiting.append(node.id)

    return eligible


def _random_transition(edges: list[Transition], rng: random.Random) -> Transition:
    weights = [edge.settings.get("RandomWeight", 1.0) for edge in edges]
    if not all(is_finite_number(value) and value >= 0 for value in weights):
        raise FormatError(f"random transition weights must be finite and nonnegative, got {weights!r}")

    numeric = cast(list[float], weights)
    total = sum(numeric)

    if not total:
        raise FormatError("random transitions have no positive weight")
    if not math.isfinite(total):
        raise FormatError(f"total random transition weight must be finite, got {total!r}")

    return rng.choices(edges, weights=numeric, k=1)[0]
