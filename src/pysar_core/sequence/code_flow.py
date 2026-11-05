"""Track controller values through SEQ branches and reopened tracks.

Build a Code with the controller opcodes of interest and pass it to follow(). The resulting Flow records reachable
states for conversion code. Unknown argument values remain None. This analysis does not execute variable arithmetic.
"""

import enum
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import NamedTuple, Self

from pysar_core.sequence.bytecode import Sequence
from pysar_core.sequence.commands import (
    COMPARING_EX_OPCODES,
    TRACKS,
    Command,
    Data,
    ExCommand,
    Jump,
    Note,
    Opcode,
    OpenTrack,
    Simple,
)

FIRST_TRACK = 0


@dataclass(frozen=True, slots=True)
class State:
    values: tuple[int | None, ...]
    compare: bool = True

    def known(self) -> tuple[int, ...] | None:
        if None in self.values:
            return None

        return tuple(value for value in self.values if value is not None)


class FrameKind(enum.IntEnum):
    CALL = 0
    LOOP = 1
    ENDLESS_LOOP = 2


FOREVER = 0


class Frame(NamedTuple):
    position: int
    kind: FrameKind


Stack = tuple[Frame, ...]
Place = tuple[int, Stack, State]
Use = tuple[State, State]


class _Node(NamedTuple):
    track: int
    position: int
    stack: Stack


@dataclass(frozen=True, slots=True)
class Code:
    commands: list[Command | Data]
    positions: dict[Command | Data, int]
    depth: int
    starts: list[int]
    setting: tuple[int, ...]
    start: State
    marks_loops: bool

    @classmethod
    def of(cls, sequence: Sequence, setting: tuple[int, ...], start: tuple[int, ...]) -> Self:
        positions = sequence.positions()
        starts = [positions[command] for command in sequence.labels.values()]
        dialect = sequence.dialect
        return cls(
            sequence.commands, positions, dialect.call_stack_depth, starts, setting, State(start), dialect.marks_loops
        )

    def at(self, index: int) -> Command | None:
        command = self.commands[index] if index < len(self.commands) else None
        return command if isinstance(command, Command) else None


@dataclass(slots=True)
class Flow:
    starts: set[tuple[int, State]] = field(default_factory=set)
    after: dict[int, set[Place]] = field(default_factory=dict)
    opens: dict[int, set[_Node]] = field(default_factory=dict)
    edges: dict[_Node, set[_Node]] = field(default_factory=dict)


def follow(code: Code) -> Flow:
    reopened: set[int] = set()
    while True:
        flow = _flow(code, reopened)
        again = _reopened(flow)
        if again <= reopened:
            return flow

        reopened |= again


def uses(code: Code, setting: set[int], places: Iterable[Place]) -> set[Use]:
    pending = [(position, stack, state, state) for position, stack, state in places]
    seen: set[tuple[int, Stack, State, State]] = set()
    found: set[Use] = set()
    while pending:
        visit = pending.pop()
        if visit in seen:
            continue

        seen.add(visit)
        index, stack, first, state = visit
        command = code.at(index)
        if command is None:
            found.add((first, state))
            continue

        runs = _runs(command, state)
        if runs and (isinstance(command, Note) or is_simple(command, Opcode.FIN)):
            found.add((first, state))

        if runs and index in setting:
            continue

        going = going_on(code, index, stack, state)
        pending += [(position, kept, first, now) for position, kept, now in going]

    return found


def going_on(code: Code, index: int, stack: Stack, state: State) -> list[Place]:
    command = code.commands[index]
    if not isinstance(command, Command) or not _runs(command, state):
        return [(index + 1, stack, state)]

    afters = _ran(code, command, state)
    return [(position, kept, after) for position, kept in _successors(code, index, stack) for after in afters]


def is_simple(command: Command | Data | None, *opcodes: int) -> bool:
    return isinstance(command, Simple) and command.opcode in opcodes


def _flow(code: Code, reopened: set[int]) -> Flow:
    flow = _Following(code, reopened)
    for index in code.starts:
        flow.start(FIRST_TRACK, index, {code.start})

    while flow.pending:
        flow.visit(*flow.pending.pop())

    return flow.flow


class _Following:
    def __init__(self, code: Code, reopened: set[int]) -> None:
        self.code = code
        self.reopened = reopened
        self.flow = Flow()
        self.pending: list[tuple[int, int, Stack, State]] = []
        self.seen: set[tuple[int, int, Stack, State]] = set()
        self.opened: dict[int, set[int]] = {}
        self.finished: dict[int, set[State]] = {}

    def start(self, track: int, index: int, states: set[State]) -> None:
        self.flow.starts |= {(index, state) for state in states}
        self.pending += [(track, index, (), state) for state in states]

    def visit(self, track: int, index: int, stack: Stack, state: State) -> None:
        if (track, index, stack, state) in self.seen:
            return

        self.seen.add((track, index, stack, state))
        command = self.code.at(index)
        if command is None:
            return

        going = going_on(self.code, index, stack, state)
        node = _Node(track, index, stack)
        edges = self.flow.edges.setdefault(node, set())
        edges |= {_Node(track, position, kept) for position, kept, _ in going}
        self.pending += [(track, *place) for place in going]
        if not _runs(command, state):
            return

        if is_simple(command, *self.code.setting):
            self.flow.after.setdefault(index, set()).update(going)

        if is_simple(command, Opcode.FIN):
            self._finish(track, state)

        if (
            isinstance(command, OpenTrack)
            and command.target is not None
            and 0 <= command.track < TRACKS
            and command.track != track
        ):
            self.flow.opens.setdefault(command.track, set()).add(node)
            target = self.code.positions[command.target]
            self._open(command.track, target)

    def _finish(self, track: int, state: State) -> None:
        finished = self.finished.setdefault(track, set())
        if track in self.reopened and state not in finished:
            finished.add(state)
            for target in self.opened.get(track, set()):
                self.start(track, target, {state})

    def _open(self, track: int, target: int) -> None:
        opened = self.opened.setdefault(track, set())
        if target not in opened:
            opened.add(target)
            states = {self.code.start} | self.finished.get(track, set())
            self.start(track, target, states)


def _reopened(flow: Flow) -> set[int]:
    reopened: set[int] = set()
    while True:
        more = {track for track, nodes in flow.opens.items() if track not in reopened and _again(flow, nodes, reopened)}
        if not more:
            return reopened

        reopened |= more


def _again(flow: Flow, nodes: set[_Node], reopened: set[int]) -> bool:
    if len(nodes) > 1:
        return True

    (node,) = nodes
    return node.track in reopened or _on_cycle(flow, node)


def _on_cycle(flow: Flow, node: _Node) -> bool:
    pending = list(flow.edges.get(node, set()))
    seen: set[_Node] = set()
    while pending:
        going = pending.pop()
        if going == node:
            return True

        if going not in seen:
            seen.add(going)
            pending += flow.edges.get(going, set())

    return False


def _runs(command: Command, state: State) -> bool:
    return state.compare or not command.conditional


def _ran(code: Code, command: Command, state: State) -> list[State]:
    if isinstance(command, ExCommand) and command.opcode in COMPARING_EX_OPCODES:
        return [replace(state, compare=True), replace(state, compare=False)]

    if not isinstance(command, Simple) or command.opcode not in code.setting:
        return [state]

    argument = command.argument
    value = argument if isinstance(argument, int) else None
    values = list(state.values)
    values[code.setting.index(command.opcode)] = value
    return [replace(state, values=tuple(values))]


def _successors(code: Code, index: int, stack: Stack) -> list[tuple[int, Stack]]:
    command = code.commands[index]
    following = index + 1
    room = len(stack) < code.depth
    if isinstance(command, Jump) and command.target is not None:
        target = code.positions[command.target]
        if command.opcode != Opcode.CALL:
            return [(target, stack)]

        if not room:
            return [(following, stack)]

        return [(target, (*stack, Frame(following, FrameKind.CALL)))]

    if is_simple(command, Opcode.RET):
        return [_returned(stack, following, code.marks_loops)]

    if isinstance(command, Simple) and command.opcode == Opcode.LOOP_START:
        forever = command.argument == FOREVER
        kind = FrameKind.ENDLESS_LOOP if forever else FrameKind.LOOP
        return [(following, (*stack, Frame(following, kind)) if room else stack)]

    if is_simple(command, Opcode.LOOP_END) and stack:
        last = stack[-1]
        if last.kind == FrameKind.CALL and code.marks_loops:
            return [(following, stack)]

        again = (last.position, stack)
        if last.kind == FrameKind.ENDLESS_LOOP:
            return [again]

        return [again, (following, stack[:-1])]

    return [] if is_simple(command, Opcode.FIN) else [(following, stack)]


def _returned(stack: Stack, following: int, marks_loops: bool) -> tuple[int, Stack]:
    for level in reversed(range(len(stack))):
        frame = stack[level]
        if frame.kind == FrameKind.CALL or not marks_loops:
            return frame.position, stack[:level]

    return following, ()
