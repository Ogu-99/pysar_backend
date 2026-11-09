"""Read SLink calls as sound events: trees of containers that end in recordings.

An SLink user (usually one actor) has root calls, which the game starts by key or through a trigger. A call is either an
asset that plays one recording or a container that picks among child calls. tree() builds a call's tree for display,
recordings() lists every recording a call can reach and pick() chooses one variation the way the containers do.

Recording names come from RuntimeAssetName, falling back to AssetName. "@Blank" plays nothing. A name may hold
placeholders like "[Badge]" that the game fills in at runtime. Recordings matches them against the known names.

Picks follow container semantics as far as they are understood. Random containers use their weights. Switch, grid and
partial blend containers depend on game state that isn't known, so they pick a child at random. Sequences play their
first step. Property curves on settings count as 1.0.
"""

import bisect
import random
import re
from collections.abc import Iterable
from dataclasses import dataclass

from pysar_core.formats import slink

BLANK = "@Blank"
# Jump containers point at other calls. Deeper chains are cut off.
MAX_DEPTH = 16
PLACEHOLDER = re.compile(r"\[[^\]]*\]")
# Parameters every asset call has. The tree shows the others only where they differ from the default.
NAME_PARAMETERS = ("AssetName", "RuntimeAssetName")
# XLNK comparison codes, as in Breath of the Wild's xlink2. Unconfirmed for these games.
COMPARISONS = {0: "==", 1: ">", 2: ">=", 3: "<", 4: "<=", 5: "!="}

Setting = float | int | str | bool | tuple[float, float] | slink.Curve | slink.Reference


@dataclass(frozen=True, slots=True)
class Step:
    """One call in an event tree.

    kind is "recording", "silence" or a container name such as "random". recording is the stored name and may hold
    placeholders. target is the key of the call a jump container continues with. Its tree isn't repeated.
    """

    call: int
    key: str
    kind: str
    recording: str | None
    settings: dict[str, Setting]
    weight: float | None
    condition: str | None
    property_name: str | None
    children: tuple["Step", ...]
    target: str | None = None


@dataclass(frozen=True, slots=True)
class Layer:
    """One recording of a picked variation.

    volume is a linear gain and pitch a frequency ratio. delay is in seconds.
    """

    recording: str
    volume: float
    pitch: float
    delay: float
    call: int


@dataclass(frozen=True, slots=True)
class Pick:
    layers: tuple[Layer, ...]
    # Calls on the picked path, root first
    path: tuple[int, ...]
    # Placeholder names with no matching recording, and other parts that can't play
    missing: tuple[str, ...]


def recording_name(call: slink.Call) -> str | None:
    """Return the recording an asset call plays, or None for containers and silence."""
    if call.container is not None:
        return None
    for name in ("RuntimeAssetName", "AssetName"):
        parameter = call.parameters.get(name)
        if parameter is not None and isinstance(parameter.value, str) and parameter.value:
            return None if parameter.value == BLANK else parameter.value
    return None


def roots(user: slink.User) -> list[int]:
    return [index for index, call in enumerate(user.calls) if call.parent == -1]


class Recordings:
    """Known recording names, with placeholder matching.

    A placeholder matches any text. Matches are found by prefix in a sorted name list and cached per pattern.
    """

    def __init__(self, names: Iterable[str]) -> None:
        self._names = sorted(set(names))
        self._known = frozenset(self._names)
        self._patterns: dict[str, tuple[str, ...]] = {}

    def __contains__(self, name: str) -> bool:
        return name in self._known

    def matches(self, name: str) -> tuple[str, ...]:
        """Return the recordings a stored name refers to. Empty when none exists."""
        if "[" not in name:
            return (name,) if name in self._known else ()
        if name not in self._patterns:
            self._patterns[name] = self._find(name)
        return self._patterns[name]

    def _find(self, pattern: str) -> tuple[str, ...]:
        prefix = pattern[: pattern.index("[")]
        compiled = _regex(pattern)
        start = bisect.bisect_left(self._names, prefix)
        found = []
        for name in self._names[start:]:
            if not name.startswith(prefix):
                break
            if compiled.fullmatch(name):
                found.append(name)
        return tuple(found)


def _regex(pattern: str) -> re.Pattern[str]:
    pieces = []
    last = 0
    for match in PLACEHOLDER.finditer(pattern):
        pieces.append(re.escape(pattern[last : match.start()]))
        pieces.append(".+")
        last = match.end()
    pieces.append(re.escape(pattern[last:]))
    return re.compile("".join(pieces))


def tree(user: slink.User, index: int, defaults: dict[str, slink.Scalar]) -> Step:
    """Build the tree of a call. defaults are the database's asset parameter defaults."""
    return _step(user, index, defaults, None, 0)


def _step(
    user: slink.User, index: int, defaults: dict[str, slink.Scalar], parent: slink.Container | None, depth: int
) -> Step:
    call = user.calls[index]
    weight, condition = _condition(call.condition, parent)
    container = call.container
    if container is None:
        recording = recording_name(call)
        return Step(
            index,
            call.key,
            "recording" if recording else "silence",
            recording,
            _settings(call, defaults),
            weight,
            condition,
            None,
            (),
        )

    if container.name == "jump":
        target = user.calls[container.children[0]].key if container.children else None
        return Step(index, call.key, "jump", None, {}, weight, condition, None, (), target)

    children = (
        ()
        if depth >= MAX_DEPTH
        else tuple(_step(user, child, defaults, container, depth + 1) for child in container.children)
    )
    return Step(index, call.key, container.name, None, {}, weight, condition, container.property_name, children)


def _settings(call: slink.Call, defaults: dict[str, slink.Scalar]) -> dict[str, Setting]:
    found: dict[str, Setting] = {}
    for name, parameter in call.parameters.items():
        if name in NAME_PARAMETERS or parameter.reference_type == -1 or parameter.value == defaults.get(name):
            continue
        value = parameter.value
        found[name] = (value.minimum, value.maximum) if isinstance(value, slink.RandomRange) else value
    return found


def _condition(condition: slink.Condition | None, parent: slink.Container | None) -> tuple[float | None, str | None]:
    if condition is None:
        return None, None
    if condition.weight is not None:
        return condition.weight, None
    if condition.kind != 0:
        return None, None
    value = condition.enum_name if condition.property_type == 0 else condition.value
    name = parent.property_name if parent is not None and parent.property_name else "property"
    return None, f"{name} {COMPARISONS.get(condition.comparison or 0, '?')} {value}"


def recordings(user: slink.User, index: int, known: Recordings) -> tuple[set[str], set[str]]:
    """List what a call can play: known recordings, and stored names that match none."""
    found: set[str] = set()
    missing: set[str] = set()
    seen: set[int] = set()
    pending = [index]
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        call = user.calls[current]
        if call.container is not None:
            pending.extend(call.container.children)
            continue
        name = recording_name(call)
        if name is None:
            continue
        matches = known.matches(name)
        if matches:
            found.update(matches)
        else:
            missing.add(name)
    return found, missing


def pick(user: slink.User, index: int, known: Recordings, seed: int = 0) -> Pick:
    """Choose one variation of a call. The same seed gives the same variation."""
    rng = random.Random(seed)
    layers: list[Layer] = []
    path: list[int] = []
    missing: list[str] = []
    _pick(user, index, known, rng, layers, path, missing, 0)
    return Pick(tuple(layers), tuple(path), tuple(dict.fromkeys(missing)))


def _pick(
    user: slink.User,
    index: int,
    known: Recordings,
    rng: random.Random,
    layers: list[Layer],
    path: list[int],
    missing: list[str],
    depth: int,
) -> None:
    if depth > MAX_DEPTH:
        missing.append(f"jumps deeper than {MAX_DEPTH} calls")
        return
    path.append(index)
    call = user.calls[index]
    container = call.container
    if container is None:
        name = recording_name(call)
        if name is None:
            return
        matches = known.matches(name)
        if not matches:
            missing.append(name)
            return
        layers.append(
            Layer(
                rng.choice(matches),
                _number(call, "Volume", rng),
                _number(call, "Pitch", rng),
                _number(call, "Delay", rng, 0.0),
                index,
            )
        )
        return

    children = list(container.children)
    if not children:
        return
    if container.name == "blend" and container.blend_all:
        chosen = children
    elif container.name == "sequence":
        chosen = children[:1]
    elif container.name in ("random", "random2"):
        weights = [_weight(user.calls[child]) for child in children]
        chosen = rng.choices(children, weights=weights)[0:1] if sum(weights) > 0 else children[:1]
    else:
        chosen = [rng.choice(children)]
    for child in chosen:
        _pick(user, child, known, rng, layers, path, missing, depth + 1)


def _weight(call: slink.Call) -> float:
    weight = call.condition.weight if call.condition is not None else None
    return weight if weight is not None and weight >= 0 else 1.0


def _number(call: slink.Call, name: str, rng: random.Random, default: float = 1.0) -> float:
    parameter = call.parameters.get(name)
    value = parameter.value if parameter is not None else default
    if isinstance(value, slink.RandomRange):
        return rng.uniform(value.minimum, value.maximum)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return default
