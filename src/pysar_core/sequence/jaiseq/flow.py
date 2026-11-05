"""Follow JaiSeq branches and the tree of child tracks.

follow() records reachable commands and track paths from an entry point. flow_of() exposes the result as editor edges.
The analysis follows possible calls and interrupts without executing register arithmetic.
"""

import enum
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import NamedTuple

from pysar_core.sequence.commands import Command
from pysar_core.sequence.flow import Branch, Edge, SequenceFlow
from pysar_core.sequence.jaiseq.bytecode import Sequence
from pysar_core.sequence.jaiseq.commands import Condition, Instruction, Item, JumpTable
from pysar_core.sequence.jaiseq.dialect import Flow, JaiDialect, Layout, Points
from pysar_core.sequence.jaiseq.jaudio1.stored import custom_points
from pysar_core.sequence.jaiseq.tracks import MAX_CHILDREN, track_number

MAX_TRACK_DEPTH = 8
CHILD_FROM_REGISTER = 0x20
CHILD_MASK = 0x0F
ONCE = 1
OUTSIDE = -1

Path = tuple[int, ...]


class _Does(enum.Enum):
    STOP = enum.auto()
    END = enum.auto()
    NEXT = enum.auto()
    JUMP = enum.auto()
    CALL = enum.auto()
    RET = enum.auto()
    LOOP_START = enum.auto()
    LOOP_END = enum.auto()
    OPEN = enum.auto()
    INTERRUPT = enum.auto()


_NAMES = {
    "jmp": _Does.JUMP,
    "jmp_f": _Does.JUMP,
    "jmp_table": _Does.JUMP,
    "call": _Does.CALL,
    "call_f": _Does.CALL,
    "call_table": _Does.CALL,
    "ret": _Does.RET,
    "ret_f": _Does.RET,
    "loop_s": _Does.LOOP_START,
    "loop_e": _Does.LOOP_END,
    "open_track": _Does.OPEN,
    "open_track_bros": _Does.OPEN,
    "set_interrupt": _Does.INTERRUPT,
    "set_int_table": _Does.INTERRUPT,
}
# These branch forms store their condition in operand zero.
_CONDITIONAL = frozenset({"call_f", "jmp_f", "ret_f"})


@dataclass(frozen=True, slots=True)
class _Move:
    does: _Does
    targets: tuple[int, ...] = ()
    conditional: bool = False
    repeats: bool = True
    child: int | None = 0
    sibling: bool = False


_STOP = _Move(_Does.STOP)
_END = _Move(_Does.END)
_NEXT = _Move(_Does.NEXT)


class _Kind(enum.IntEnum):
    CALL = 0
    LOOP = 1
    # A one-pass loop cannot create a backward flow edge.
    LOOP_ONCE = 2


class _Frame(NamedTuple):
    kind: _Kind
    resume: int
    entry: int


# Frame identity and depth distinguish recursive visits to the same code.
_Key = tuple[_Frame | None, int, int]


@dataclass(slots=True)
class _Level:
    places: set[int] = field(default_factory=set)
    # Returns and loop exits resume these enclosing levels.
    exits: set[int] = field(default_factory=set)
    # Nested calls and loops retain their own reachability state.
    children: set[_Key] = field(default_factory=set)
    # Track openings and interrupt registrations add reachable entry points.
    opens: set[int] = field(default_factory=set)
    interrupts: set[int] = field(default_factory=set)


@dataclass(slots=True)
class Reach:
    places: set[int]
    opens: set[int]
    interrupts: set[int]


@dataclass(frozen=True, slots=True)
class Followed:
    paths: dict[Path, frozenset[int]]
    edges: frozenset[Edge]


def flow_of(sequence: Sequence, start: str | Command, positions: Mapping[Item, int] | None = None) -> SequenceFlow:
    followed = follow(sequence, start, positions)
    numbers: dict[int, set[int]] = {}
    for path, places in followed.paths.items():
        number = track_number(path)
        for place in places:
            numbers.setdefault(place, set()).add(number)

    # Intern equal track sets to share reachability data across commands.
    shared: dict[frozenset[int], frozenset[int]] = {}
    tracks = {}
    for place, found in numbers.items():
        key = frozenset(found)
        tracks[place] = shared.setdefault(key, key)

    return SequenceFlow(tracks, followed.edges)


def follow(sequence: Sequence, start: str | Command, positions: Mapping[Item, int] | None = None) -> Followed:
    if positions is None:
        positions = sequence.positions()

    first = _first_place(sequence, start, positions)
    code = Code(sequence, positions)
    paths: dict[Path, set[int]] = {}
    edges = code.edges
    pending: list[tuple[Path, int]] = [((), first)]
    seen: set[tuple[Path, int]] = set()
    called = not isinstance(start, str)
    while pending:
        path, place = pending.pop()
        if (path, place) in seen:
            continue

        seen.add((path, place))
        reach = code.reach(place, called=called and not path and place == first)
        paths.setdefault(path, set()).update(reach.places)
        for setter in reach.interrupts:
            pending += [(path, handler) for handler in code.move(setter).targets]

        for opener in reach.opens:
            pending += _opened(code, path, opener, edges)

    followed = {path: frozenset(places) for path, places in paths.items()}
    return Followed(followed, frozenset(edges))


def _first_place(sequence: Sequence, start: str | Command, positions: Mapping[Item, int]) -> int:
    if isinstance(start, str):
        command = sequence.labels.get(start)
        if command is None:
            raise ValueError(f"sequence has no label {start!r}")
    else:
        command = start

    place = positions.get(command)
    if place is None:
        raise ValueError("entry-point command is absent from the sequence")

    return place


def _opened(code: "Code", path: Path, opener: int, edges: set[Edge]) -> list[tuple[Path, int]]:
    move = code.move(opener)
    if move.sibling and not path:
        # The root track has no parent for open_track_sibling.
        return []

    base = path[:-1] if move.sibling else path
    children = range(MAX_CHILDREN) if move.child is None else (move.child,)
    opened = []
    for target in move.targets:
        for child in children:
            child_path = (*base, child)
            number = None if move.child is None else track_number(child_path)
            edges.add(Edge(opener, target, Branch.OPEN_TRACK, track=number))
            if len(child_path) <= MAX_TRACK_DEPTH:
                opened.append((child_path, target))

    return opened


class Code:
    def __init__(self, sequence: Sequence, positions: Mapping[Item, int]) -> None:
        self.commands = sequence.commands
        self.dialect: JaiDialect = sequence.dialect
        self.positions = positions
        self.depth = sequence.dialect.call_stack_depth
        self.moves: list[_Move | None] = [None] * len(self.commands)
        self.levels: dict[_Key, _Level] = {}
        self.reaches: dict[tuple[int, bool], Reach] = {}
        self.edges: set[Edge] = set()

    def move(self, place: int) -> _Move:
        if not 0 <= place < len(self.moves):
            return _STOP

        move = self.moves[place]
        if move is None:
            move = self.moves[place] = _move_of(self.commands[place], self.dialect, self.positions)

        return move

    def reach(self, start: int, *, called: bool = False) -> Reach:
        reach = self.reaches.get((start, called))
        if reach is not None:
            return reach

        key: _Key = (None, 0, start)
        if called:
            key = (_Frame(_Kind.CALL, OUTSIDE, start), 1, start)

        root = self.level(key)
        reach = Reach(set(root.places), set(root.opens), set(root.interrupts))
        pending = list(root.children)
        seen: set[_Key] = set()
        while pending:
            key = pending.pop()
            if key in seen:
                continue

            seen.add(key)
            level = self.levels[key]
            reach.places |= level.places
            reach.opens |= level.opens
            reach.interrupts |= level.interrupts
            pending += level.children

        self.reaches[start, called] = reach
        return reach

    def level(self, key: _Key) -> _Level:
        level = self.levels.get(key)
        if level is None:
            frame, depth, place = key
            level = self.levels[key] = _Level()
            self._run(level, frame, depth, place)

        return level

    def _run(self, level: _Level, frame: _Frame | None, depth: int, entry: int) -> None:
        places = level.places
        pending = [entry]
        while pending:
            place = pending.pop()
            if place in places:
                continue

            move = self.move(place)
            does = move.does
            if does is _Does.STOP:
                continue

            places.add(place)
            following = place + 1
            if move.conditional or does in (_Does.NEXT, _Does.OPEN):
                pending.append(following)

            if does is _Does.JUMP:
                for target in move.targets:
                    self._edge(place, target, Branch.JUMP, move.conditional)

                pending += move.targets
            elif does is _Does.CALL:
                self._call(level, depth, place, move, pending)
            elif does is _Does.RET:
                self._return(level, frame, place, move.conditional, pending)
            elif does is _Does.LOOP_START:
                kind = _Kind.LOOP if move.repeats else _Kind.LOOP_ONCE
                self._deeper(level, depth, _Frame(kind, following, following), pending)
            elif does is _Does.LOOP_END:
                self._loop_end(level, frame, place, pending)
            elif does is _Does.OPEN:
                level.opens.add(place)
            elif does is _Does.INTERRUPT:
                level.interrupts.add(place)
                pending.append(following)
                for target in move.targets:
                    self._edge(place, target, Branch.CALL, True)

    def _call(self, level: _Level, depth: int, place: int, move: _Move, pending: list[int]) -> None:
        following = place + 1
        if not move.targets or depth >= self.depth:
            pending.append(following)
            return

        for target in move.targets:
            self._edge(place, target, Branch.CALL, move.conditional)
            self._deeper(level, depth, _Frame(_Kind.CALL, following, target), pending)

    def _deeper(self, level: _Level, depth: int, frame: _Frame, pending: list[int]) -> None:
        if depth >= self.depth:
            pending.append(frame.resume)
            return

        key = (frame, depth + 1, frame.entry)
        level.children.add(key)
        pending += self.level(key).exits

    def _return(self, level: _Level, frame: _Frame | None, place: int, conditional: bool, pending: list[int]) -> None:
        if frame is None:
            pending.append(place + 1)
            return

        self._edge(place, frame.resume, Branch.RETURN, conditional)
        level.exits.add(frame.resume)

    def _loop_end(self, level: _Level, frame: _Frame | None, place: int, pending: list[int]) -> None:
        following = place + 1
        if frame is None:
            pending.append(following)
            return

        level.exits.add(following)
        if frame.kind is not _Kind.LOOP_ONCE:
            self._edge(place, frame.resume, Branch.LOOP, False)
            pending.append(frame.resume)

    def _edge(self, source: int, target: int, branch: Branch, conditional: bool) -> None:
        if target != OUTSIDE:
            self.edges.add(Edge(source, target, branch, conditional))


def _move_of(item: Item, dialect: JaiDialect, positions: Mapping[Item, int]) -> _Move:
    if not isinstance(item, Command):
        return _STOP

    if not isinstance(item, Instruction):
        return _NEXT

    info = dialect.info(item.opcode)
    does = _NAMES.get(info.name)
    if does is None:
        return _END if info.flow is Flow.ENDS else _NEXT

    if does is _Does.LOOP_START:
        count = item.operands[0] if item.operands else 0
        return _Move(does, repeats=not isinstance(count, int) or count > ONCE)

    targets = _targets(item, dialect, positions)
    if does is _Does.OPEN:
        return _open_move(item, dialect, info.name, targets)

    if does is _Does.INTERRUPT:
        # JAudio2 interrupt commands select a mask. set_int_table supplies the vector addresses.
        return _Move(does, targets) if targets else _NEXT

    conditional = False
    if info.name in _CONDITIONAL:
        holds = _condition(item.operands[0], dialect)
        if holds is None:
            return _NEXT

        conditional = holds

    return _Move(does, targets, conditional)


def _condition(operand: object, dialect: JaiDialect) -> bool | None:
    if not isinstance(operand, int):
        return True

    condition = operand & dialect.condition_mask
    if condition == Condition.ALWAYS:
        return False

    if condition in tuple(Condition):
        return True

    return None


def _targets(command: Instruction, dialect: JaiDialect, positions: Mapping[Item, int]) -> tuple[int, ...]:
    info = dialect.info(command.opcode)
    if info.layout is Layout.CUSTOM:
        first = command.operands[0] if command.operands else None
        if not isinstance(first, int):
            return ()

        points = custom_points(command.opcode, first)
    else:
        points = {index: info.points for index in info.addresses if info.points}

    targets: list[int] = []
    for index, pointing in points.items():
        operand = command.operands[index] if index < len(command.operands) else None
        if pointing is Points.CODE and isinstance(operand, Command):
            targets.append(positions[operand])
        elif pointing is Points.JUMP_TABLE and isinstance(operand, JumpTable):
            targets += [positions[target] for target in operand.targets]

    return tuple(dict.fromkeys(targets))


def _open_move(command: Instruction, dialect: JaiDialect, name: str, targets: tuple[int, ...]) -> _Move:
    first = command.operands[0] if command.operands else None
    child: int | None = None
    if isinstance(first, int):
        child = first
        if dialect.generation == 1:
            child = None if first & CHILD_FROM_REGISTER else first & CHILD_MASK

    if child is not None and child >= MAX_CHILDREN:
        # This child selector opens no track in the game.
        return _NEXT

    sibling = name == "open_track_bros"
    return _Move(_Does.OPEN, targets, child=child, sibling=sibling)


__all__ = ["MAX_TRACK_DEPTH", "Code", "Followed", "Reach", "flow_of", "follow"]
