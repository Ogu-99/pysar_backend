"""Advance Alto BGM graphs and emit timed recording actions.

Runtime owns one event's properties and active branches. Call advance() with an absolute time in seconds or update() to
change properties at the current time. Actions describe recording starts and stops without loading audio.
"""

import heapq
import itertools
import math
import random
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Literal

from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.formats import byml
from pysar_core.game_audio.alto.catalog import Catalog, Node, Settings, Transition, is_finite_number
from pysar_core.game_audio.alto.conditions import Scalar

if TYPE_CHECKING:
    from pysar_core.sounds.timing import Duration

MAX_OPERATIONS_PER_ADVANCE = 4096
MAX_ACTIVE_NODES = 1024
TIME_TOLERANCE = 1e-9


@dataclass(frozen=True, slots=True)
class Fade:
    seconds: float = 0.0
    curve: str = "Linear"


@dataclass(frozen=True, slots=True)
class Action:
    """Describe a recording change at an absolute event time.

    time and fade_seconds use seconds. offset is the initial position in the recording's playback timeline.
    """

    kind: Literal["start", "stop", "volume"]
    time: float
    instance: int
    node_id: str
    key: str
    offset: float = 0.0
    volume: float = 1.0
    track_volumes: tuple[float, ...] = ()
    fade_seconds: float = 0.0
    fade_curve: str = "Linear"


@dataclass(frozen=True, slots=True)
class Voice:
    instance: int
    node_id: str
    key: str
    started: float
    offset: float
    volume: float
    track_volumes: tuple[float, ...]
    ends: float | None


@dataclass(slots=True)
class _Running:
    instance: int
    node: Node
    end: float | None = None
    voice: Voice | None = None
    inherited_fade: Fade | None = None
    satisfied: dict[int, float] = field(default_factory=dict)
    ended: bool = False
    departing: bool = False


@dataclass(order=True, slots=True)
class _Scheduled:
    time: float
    order: int
    kind: Literal["enter", "leave"] = field(compare=False)
    instance: int = field(default=0, compare=False)
    node_id: str = field(default="", compare=False)
    fade: Fade | None = field(default=None, compare=False)


class Runtime:
    """Keep one event's mutable graph state. Callers must serialize access to each instance."""

    def __init__(
        self,
        catalog: Catalog,
        event: str,
        properties: Mapping[str, Scalar] | None = None,
        *,
        seed: int = 0,
        duration: Callable[[Node], "Duration"] | None = None,
    ) -> None:
        self.catalog = catalog
        self.event = catalog.events[event]
        self.properties = catalog.property_values(event, properties)
        self.time = 0.0
        self._duration = duration
        self._rng = random.Random(seed)
        self._nodes = {node.id: node for node in self.event.nodes}
        self._running: dict[int, _Running] = {}
        self._schedule: list[_Scheduled] = []
        self._ids = itertools.count(1)
        self._order = itertools.count()
        self._actions: list[Action] = []
        self._problems: list[str] = []
        self._stopped = False
        self._operations = 0
        starts = [node for node in self.event.nodes if node.kind == "Start"]
        if len(starts) != 1:
            raise FormatError(f"event {event!r} must have exactly one Start node, got {len(starts)}")

        self._parameters: dict[int, Settings] = {}
        raw = self.event.settings.get("TransitionParam", [])

        if not isinstance(raw, list):
            raise FormatError(f"event {event!r} TransitionParam must be an array")

        for value in raw:
            if not isinstance(value, dict) or type(value.get("Index")) is not int:
                raise FormatError(f"event {event!r} transition parameter record needs an integer Index")
            index = value["Index"]
            assert isinstance(index, int)
            if index in self._parameters:
                raise FormatError(f"event {event!r} has duplicate transition parameter index {index!r}")

            self._parameters[index] = value
        self._queue(0.0, "enter", node_id=starts[0].id)

    @property
    def active(self) -> tuple[Voice, ...]:
        return tuple(r.voice for r in self._running.values() if r.voice is not None)

    @property
    def waiting(self) -> tuple[str, ...]:
        return tuple(r.node.id for r in self._running.values() if r.voice is None)

    @property
    def problems(self) -> tuple[str, ...]:
        return tuple(self._problems)

    @property
    def finished(self) -> bool:
        return not self._running and not self._schedule

    def advance(self, seconds: float) -> tuple[Action, ...]:
        """Advance to an absolute event time and return actions since the previous call.

        Raises:
            ValueError: If the target time is nonfinite or precedes the current clock.
            FormatError: If an authored graph value is invalid.
            UnsupportedError: If playback needs unverified graph behavior.
        """
        if not is_finite_number(seconds) or seconds < self.time:
            raise ValueError(f"runtime clock must be finite and at least {self.time!r}, got {seconds!r}")

        self._actions = []
        self._operations = 0

        try:
            while True:
                self._settle()
                upcoming = self._next_time()
                if upcoming is None or upcoming > seconds + TIME_TOLERANCE:
                    break
                self.time = max(self.time, upcoming)
            self.time = seconds
            self._settle()
        except (FormatError, UnsupportedError) as error:
            message = str(error)
            if message not in self._problems:
                self._problems.append(message)
            raise

        return tuple(self._actions)

    def update(self, properties: Mapping[str, Scalar]) -> tuple[Action, ...]:
        """Apply property changes and evaluate transitions at the current clock."""
        if self._stopped:
            raise ValueError(f"event {self.event.name!r} has stopped")

        self.properties = self.catalog.property_values(self.event.name, {**self.properties, **properties})

        return self.advance(self.time)

    def stop(self) -> tuple[Action, ...]:
        """End all branches using the event's stop fade and discard pending transitions."""
        fade = Fade(
            self._seconds(self.event.settings.get("StopFadeTime", 0.0)),
            str(self.event.settings.get("StopFadeCurveType", "Linear")),
        )

        self._actions = []
        for running in tuple(self._running.values()):
            self._silence(running, fade)

        self._running.clear()
        self._schedule.clear()
        self._stopped = True

        return tuple(self._actions)

    def _queue(
        self,
        time: float,
        kind: Literal["enter", "leave"],
        *,
        instance: int = 0,
        node_id: str = "",
        fade: Fade | None = None,
    ) -> None:
        heapq.heappush(self._schedule, _Scheduled(time, next(self._order), kind, instance, node_id, fade))

    def _count_operation(self) -> None:
        self._operations += 1
        if self._operations > MAX_OPERATIONS_PER_ADVANCE:
            raise UnsupportedError(
                f"event {self.event.name!r} exceeded {MAX_OPERATIONS_PER_ADVANCE} operations in one clock advance. "
                "Check for an immediate graph cycle"
            )

    def _settle(self) -> None:
        changed = True
        while changed:
            changed = False
            while self._schedule and self._schedule[0].time <= self.time + TIME_TOLERANCE:
                self._count_operation()
                task = heapq.heappop(self._schedule)
                if task.kind == "enter":
                    self._enter(task.node_id, task.fade)
                else:
                    running = self._running.pop(task.instance, None)
                    if running is not None:
                        self._silence(running, task.fade or Fade())

                changed = True

            for running in tuple(self._running.values()):
                if running.instance not in self._running:
                    continue
                self._update_volume(running)
                if running.departing:
                    continue
                if self._evaluate(running):
                    self._count_operation()
                    changed = True

    def _enter(self, node_id: str, fade: Fade | None) -> None:
        if len(self._running) >= MAX_ACTIVE_NODES:
            raise UnsupportedError(f"event {self.event.name!r} exceeds {MAX_ACTIVE_NODES} active graph branches")

        if node_id not in self._nodes:
            raise FormatError(f"event {self.event.name!r} has no node {node_id!r}")

        node = self._nodes[node_id]
        running = _Running(next(self._ids), node, inherited_fade=fade)
        self._running[running.instance] = running

        if node.kind == "Asset":
            self._start_voice(running, fade)
        elif node.kind == "Wait":
            if not _flag(node, "IsInfinity", False):
                running.end = _time_after(self.time, self._seconds(node.settings.get("WaitTime", 0.0)))
        elif node.kind in ("WriteProperty", "IncrementProperty"):
            name = node.settings.get("TargetProperty")
            if not isinstance(name, str) or name not in self.properties:
                raise FormatError(f"node {node.id!r} references undeclared property {name!r}")

            if node.kind == "IncrementProperty":
                value = self.properties[name]
                if not isinstance(value, (int, float)) or isinstance(value, bool):
                    raise FormatError(f"node {node.id!r} requires numeric property {name!r}, got {value!r}")
                value += 1
            else:
                raw_value = node.settings.get("Value")
                if not isinstance(raw_value, (str, bool, int, float)):
                    raise FormatError(f"node {node.id!r} requires a scalar value for property {name!r}")
                value = raw_value
            try:
                self.properties = self.catalog.property_values(self.event.name, {**self.properties, name: value})
            except ValueError as error:
                raise FormatError(f"node {node.id!r} cannot write property {name!r} with value {value!r}") from error
        elif node.kind not in ("Start", "Fork", "Switch", "Random"):
            raise UnsupportedError(f"node {node.id!r} has unsupported type {node.kind!r}")

    def _start_voice(self, running: _Running, fade: Fade | None) -> None:
        node = running.node
        if node.asset_key is None:
            raise FormatError(f"asset node {node.id!r} has no SLink key")
        offset = self._seconds(node.settings.get("StartOffset", 0.0))
        if _flag(node, "IsDurationInfinity", False):
            length = None
        elif _flag(node, "IsDurationAuto", True):
            if self._duration is None:
                raise UnsupportedError(f"asset {node.asset_key!r} requires a callback to determine its duration")

            duration = self._duration(node)
            length = None if duration.loop is not None else duration.seconds
            if length is not None:
                length = max(0.0, length - offset)
        else:
            length = self._seconds(node.settings.get("Duration", 0.0))

        running.end = None if length is None else _time_after(self.time, length)
        volume, track_volumes = self._gain(node)
        running.voice = Voice(
            running.instance, node.id, node.asset_key, self.time, offset, volume, track_volumes, running.end
        )

        fade = fade or self._fade(node.settings, "FadeInTime", "FadeInType")
        self._actions.append(
            Action(
                "start",
                self.time,
                running.instance,
                node.id,
                node.asset_key,
                offset,
                volume,
                track_volumes,
                fade.seconds,
                fade.curve,
            )
        )

    def _update_volume(self, running: _Running) -> None:
        if running.voice is not None:
            volume, track_volumes = self._gain(running.node)
            if (volume, track_volumes) != (running.voice.volume, running.voice.track_volumes):
                running.voice = replace(running.voice, volume=volume, track_volumes=track_volumes)
                self._actions.append(
                    Action(
                        "volume",
                        self.time,
                        running.instance,
                        running.node.id,
                        running.voice.key,
                        volume=volume,
                        track_volumes=track_volumes,
                    )
                )

    def _evaluate(self, running: _Running) -> bool:
        node = running.node
        if running.end is not None and self.time + TIME_TOLERANCE >= running.end:
            running.ended = True
        eligible = self._eligible_transitions(running)
        if eligible:
            self._depart(running, eligible)
            return True
        if running.ended:
            self._silence(running, self._fade(node.settings, "FadeOutTime", "FadeOutType"))
        if (running.ended and not any(t.kind == "End" for t in node.transitions)) or (
            node.kind in ("Start", "Fork", "WriteProperty", "IncrementProperty") and not node.transitions
        ):
            del self._running[running.instance]
            return True
        return False

    def _eligible_transitions(self, running: _Running) -> list[Transition]:
        node = running.node
        eligible = []
        for index, edge in enumerate(node.transitions):
            if edge.kind not in ("Playing", "End"):
                raise UnsupportedError(f"node {node.id!r} has unsupported transition type {edge.kind!r}")

            if (edge.kind == "End") != running.ended:
                running.satisfied.pop(index, None)
                continue

            forced = node.kind == "Start"
            if not forced and edge.condition is not None and not edge.condition.evaluate(self.properties):
                running.satisfied.pop(index, None)
                continue

            first = running.satisfied.setdefault(index, self.time)
            debounce = 0.0 if forced else self._seconds(edge.settings.get("TimeFulfillCondition", 0.0))

            if self.time + TIME_TOLERANCE < _time_after(first, debounce):
                continue

            eligible.append(edge)
            if node.kind not in ("Fork", "Random"):
                break

        if eligible and node.kind == "Random":
            weights = [self._number(edge.settings.get("RandomWeight", 1.0)) for edge in eligible]
            total = sum(weights)
            if not math.isfinite(total) or total <= 0:
                raise FormatError(f"random weights for node {node.id!r} must have a finite positive sum, got {total!r}")

            return self._rng.choices(eligible, weights=weights, k=1)

        return eligible

    def _depart(self, running: _Running, edges: list[Transition]) -> None:
        stops: list[tuple[float, Fade]] = []
        arrivals: list[tuple[float, str, Fade | None]] = []
        for edge in edges:
            parameters = self._transition_parameters(running.node, edge)
            stop_time = _time_after(self.time, self._seconds(parameters.get("SourceEndOffset", 0.0)))

            source_fade = self._transition_fade(parameters, "SourceFadeOut")
            if source_fade is None:
                source_fade = self._fade(running.node.settings, "FadeOutTime", "FadeOutType")

            destination_fade = self._transition_fade(parameters, "DestinationFadeIn") or running.inherited_fade

            destination = parameters.get("DestinationStart", "SourceEnd")
            start_time = _time_after(stop_time, self._seconds(parameters.get("DestinationStartOffset", 0.0)))

            if destination == "SourceFinished":
                start_time = _time_after(start_time, source_fade.seconds)
            stops.append((stop_time, source_fade))
            arrivals.append((start_time, edge.destination, destination_fade))

        # A rejected fork branch must leave the schedule unchanged for every branch.
        running.departing = True
        for time, node_id, fade in arrivals:
            self._queue(time, "enter", node_id=node_id, fade=fade)

        stop_time, fade = min(stops, key=lambda pair: pair[0])
        self._queue(stop_time, "leave", instance=running.instance, fade=fade)

    def _transition_parameters(self, node: Node, edge: Transition) -> Settings:
        index = edge.settings.get("TransitionParamIndex")
        if index is None:
            return {}

        if type(index) is not int or index not in self._parameters:
            raise FormatError(f"transition from {node.id!r} refers to missing parameter record {index!r}")

        record = self._parameters[index]
        if record.get("Src", node.id) != node.id or record.get("Dst", edge.destination) != edge.destination:
            raise FormatError(f"transition parameter {index!r} does not match edge {node.id!r} to {edge.destination!r}")

        mode = record.get("SourceEndType", "Immediate")
        if mode != "Immediate":
            raise UnsupportedError(f"transition mode {mode!r} requires recording beat/marker metadata")

        position = record.get("DestinationStartPositionType", "Beginning")

        if position != "Beginning":
            raise UnsupportedError(f"destination position {position!r} is not supported")

        destination = record.get("DestinationStart", "SourceEnd")

        if destination not in ("SourceEnd", "SourceFinished"):
            raise UnsupportedError(f"destination start {destination!r} is not supported")

        return record

    def _silence(self, running: _Running, fade: Fade) -> None:
        voice = running.voice
        if voice is not None:
            self._actions.append(
                Action(
                    "stop",
                    self.time,
                    voice.instance,
                    voice.node_id,
                    voice.key,
                    fade_seconds=fade.seconds,
                    fade_curve=fade.curve,
                )
            )
            running.voice = None

    def _next_time(self) -> float | None:
        upcoming = [self._schedule[0].time] if self._schedule else []
        for running in self._running.values():
            if running.departing:
                continue

            if running.end is not None and not running.ended:
                upcoming.append(running.end)

            for index, first in running.satisfied.items():
                delay = self._seconds(running.node.transitions[index].settings.get("TimeFulfillCondition", 0.0))

                deadline = _time_after(first, delay)
                if deadline > self.time + TIME_TOLERANCE:
                    upcoming.append(deadline)

        return min(upcoming) if upcoming else None

    def _gain(self, node: Node) -> tuple[float, tuple[float, ...]]:
        volume = self._number(node.settings.get("NodeVolume", 1.0))
        track_volumes = node.settings.get("Volume", [])
        if not isinstance(track_volumes, list):
            raise FormatError(f"asset {node.asset_key!r} track volumes must be an array")
        return volume, tuple(self._number(value) for value in track_volumes)

    def _number(self, value: byml.Value) -> float:
        if isinstance(value, str):
            value = self.properties.get(value)
        if not is_finite_number(value) or value < 0:
            raise UnsupportedError(f"audio values must be finite nonnegative numbers, got {value!r}")
        return float(value)

    def _seconds(self, value: byml.Value) -> float:
        if isinstance(value, dict):
            amount = self._time_number(value.get("Value", 0.0))
            kind = value.get("Type", "Second")
            if kind == "Second":
                return amount
            if kind != "Beat":
                raise UnsupportedError(f"audio time unit {kind!r} is not supported")
            tempo = self._number(value.get("Tempo", self.event.settings.get("BgmDefaultTempo", 120.0)))

            if tempo <= 0:
                raise FormatError(f"beat duration requires a positive tempo, got {tempo!r}")

            return self._time_number(amount / tempo * 60.0)
        return self._time_number(value)

    def _time_number(self, value: byml.Value) -> float:
        if isinstance(value, str):
            value = self.properties.get(value)
        if not is_finite_number(value):
            raise FormatError(f"audio times must be finite numbers, got {value!r}")
        if value < -TIME_TOLERANCE:
            raise UnsupportedError(f"negative audio time {value!r} requires pre-roll scheduling")
        return max(0.0, float(value))

    def _fade(self, settings: Settings, time_key: str, curve_key: str) -> Fade:
        return Fade(self._seconds(settings.get(time_key, 0.0)), str(settings.get(curve_key, "Linear")))

    def _transition_fade(self, settings: Settings, key: str) -> Fade | None:
        value = settings.get(key)
        if value is None:
            return None
        if not isinstance(value, dict):
            raise FormatError(f"transition fade {key!r} must be a dictionary")
        return self._fade(value, "FadeTime", "FadeCurveType")


def _flag(node: Node, name: str, default: bool) -> bool:
    value = node.settings.get(name, default)
    if not isinstance(value, bool):
        raise FormatError(f"node {node.id!r} requires a boolean {name!r} setting, got {value!r}")
    return value


def _time_after(time: float, delay: float) -> float:
    end = time + delay
    if not math.isfinite(end):
        raise FormatError(f"scheduled audio time exceeds the finite clock range: {time!r} + {delay!r}")
    return end
