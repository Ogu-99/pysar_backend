# TODO DOCUMENT

import enum
from collections.abc import Mapping
from dataclasses import dataclass, field

from pysar_core.sequence.code_flow import FIRST_TRACK, FOREVER, Frame, FrameKind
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

FALSE = 1 << 0
TRUE = 1 << 1
State = int

Key = tuple[Frame, int, int]


class _Does(enum.Enum):
    STOP = enum.auto()
    NEXT = enum.auto()
    COMPARE = enum.auto()
    OPEN = enum.auto()
    JUMP = enum.auto()
    CALL = enum.auto()
    RET = enum.auto()
    LOOP_START = enum.auto()
    LOOP_END = enum.auto()
    FIN = enum.auto()


class _Leaving(enum.Enum):
    GOING_ON = enum.auto()
    RETURNING = enum.auto()


Exit = tuple[_Leaving, int, int]


@dataclass(slots=True)
class _Level:
    states: set[State] = field(default_factory=set)
    exits: set[Exit] = field(default_factory=set)
    children: set[Key] = field(default_factory=set)
    fins: int = 0
    opens: set[int] = field(default_factory=set)
    places: set[int] = field(default_factory=set)


@dataclass(slots=True)
class _Reach:
    places: set[int]
    fins: int
    opens: set[int]
    executed: set[int]


@dataclass(frozen=True, slots=True)
class Followed:
    tracks: dict[int, frozenset[int]]
    branches: set[tuple[int, int]]
    opens: set[int]
    executed: set[int]


def follow(
    commands: list[Command | Data],
    positions: Mapping[Command | Data, int],
    depth: int,
    marks_loops: bool,
    first: int,
) -> Followed:
    levels = _Levels(commands, positions, depth, marks_loops)
    reopened: set[int] = set()
    while True:
        tracks = levels.tracks(first, reopened)
        again = _Reopening(levels, tracks).reopened()
        if again <= reopened:
            break

        reopened |= again

    runs: dict[int, frozenset[int]] = {}
    opens: set[int] = set()
    executed: set[int] = set()
    for track, (_, reach) in tracks.items():
        alone = frozenset((track,))
        for place in reach.places:
            known = runs.get(place)
            runs[place] = alone if known is None else known | alone

        opens |= reach.opens
        executed |= reach.executed

    return Followed(runs, levels.branches, opens, executed)


class _Levels:
    def __init__(
        self,
        commands: list[Command | Data],
        positions: Mapping[Command | Data, int],
        depth: int,
        marks_loops: bool,
    ) -> None:
        self.commands = commands
        self.positions = positions
        self.depth = depth
        self.marks_loops = marks_loops
        count = len(commands)
        self.does: list[_Does | None] = [None] * count
        self.does.append(_Does.STOP)
        self.targets = [-1] * (count + 1)
        self.conditional = [False] * (count + 1)
        self.jumps_to = [-1] * (count + 1)
        self.branching = [False] * (count + 1)
        self.loops: dict[int, FrameKind] = {}
        self.opened: dict[int, int] = {}
        self.levels: dict[Key, _Level] = {}
        self.opening: dict[Key, bool] = {}
        self.branches: set[tuple[int, int]] = set()

    def _describe(self, place: int) -> _Does:
        command = self.commands[place]
        does = _Does.STOP
        if isinstance(command, Note):
            self.conditional[place] = command.conditional
            does = _Does.NEXT
        elif isinstance(command, Command):
            self.conditional[place] = command.conditional
            does = self._describe_other(place, command)

        self.does[place] = does
        return does

    def _describe_other(self, place: int, command: Command) -> _Does:
        if isinstance(command, Jump):
            self.branching[place] = True
            if command.target is None:
                return _Does.NEXT

            target = self.positions[command.target]
            self.targets[place] = self.jumps_to[place] = target
            return _Does.CALL if command.opcode == Opcode.CALL else _Does.JUMP

        if isinstance(command, OpenTrack):
            if command.target is None or not 0 <= command.track < TRACKS:
                return _Does.NEXT

            self.targets[place] = self.positions[command.target]
            self.opened[place] = command.track
            return _Does.OPEN

        if isinstance(command, ExCommand):
            compares = command.opcode in COMPARING_EX_OPCODES
            return _Does.COMPARE if compares else _Does.NEXT

        if not isinstance(command, Simple):
            return _Does.NEXT

        does = _SIMPLE.get(command.opcode, _Does.NEXT)
        self.branching[place] = does in (_Does.RET, _Does.LOOP_END)
        if does is _Does.LOOP_START:
            forever = command.argument == FOREVER
            self.loops[place] = FrameKind.ENDLESS_LOOP if forever else FrameKind.LOOP

        return does

    #
    # Tracks
    #

    def tracks(self, first: int, reopened: set[int]) -> dict[int, tuple[_Level, _Reach]]:
        roots: dict[int, _Level] = {}
        reaches: dict[int, _Reach] = {}
        starts: dict[int, set[State]] = {FIRST_TRACK: {first << 1 | 1}}
        while True:
            for track, states in starts.items():
                root = roots.setdefault(track, _Level())
                self._run(root, None, 0, list(states))
                root.places = {state >> 1 for state in root.states}
                reach = self._reach_of(root)

                reach.opens = {
                    place for place in reach.opens if self.opened[place] != track
                }
                reaches[track] = reach

            again: dict[int, set[State]] = {FIRST_TRACK: {first << 1 | 1}}
            for reach in reaches.values():
                for place in reach.opens:
                    track = self.opened[place]
                    known = reaches.get(track)
                    fins = known.fins if known is not None and track in reopened else 0
                    target = self.targets[place] << 1
                    found = again.setdefault(track, set())
                    found.add(target | 1)
                    found.update(target | result for result in _results(fins))

            if again == starts:
                return {track: (roots[track], reaches[track]) for track in roots}

            starts = again

    #
    # Levels
    #

    def level(self, key: Key) -> _Level:
        level = self.levels.get(key)
        if level is None:
            frame, depth, result = key
            entry = frame.position
            if frame.kind is FrameKind.CALL:
                entry = self.targets[frame.position - 1]

            level = _Level()
            self._run(level, frame, depth, [entry << 1 | result])
            level.places = {state >> 1 for state in level.states}
            self.levels[key] = level

        return level

    def _run(self, level: _Level, frame: Frame | None, depth: int, pending: list[State]) -> None:
        states = level.states
        room = depth < self.depth
        does = self.does
        conditional = self.conditional
        while pending:
            state = pending.pop()
            place = state >> 1
            what = does[place]
            if what is None:
                what = self._describe(place)

            if what is _Does.STOP or state in states:
                continue

            states.add(state)
            result = state & 1
            if conditional[place] and not result:
                self._branch(place, place + 1)
                pending.append(state + 2)
            elif what is _Does.NEXT:
                pending.append(state + 2)
            elif what is _Does.COMPARE:
                following = (place + 1) << 1
                pending += (following, following | 1)
            elif what is _Does.JUMP:
                target = self.targets[place]
                self._branch(place, target)
                pending.append(target << 1 | result)
            elif what is _Does.OPEN:
                level.opens.add(place)
                pending.append(state + 2)
            elif what is _Does.CALL or what is _Does.LOOP_START:
                if room:
                    self._deeper(level, frame, depth, place, result, pending)
                else:
                    self._branch(place, place + 1)
                    pending.append(state + 2)
            elif what is _Does.RET:
                self._return(level, frame, place, result, pending)
            elif what is _Does.LOOP_END:
                self._loop_end(level, frame, place, result, pending)
            else:
                level.fins |= 1 << result

    def _deeper(
        self,
        level: _Level,
        frame: Frame | None,
        depth: int,
        place: int,
        result: int,
        pending: list[State],
    ) -> None:
        kind = self.loops.get(place, FrameKind.CALL)
        if kind is FrameKind.CALL:
            self._branch(place, self.targets[place])

        key = (Frame(place + 1, kind), depth + 1, result)
        level.children.add(key)
        for leaving, where, after in self.level(key).exits:
            if leaving is _Leaving.GOING_ON:
                pending.append(where << 1 | after)
            else:
                self._return(level, frame, where, after, pending)

    def _return(
        self,
        level: _Level,
        frame: Frame | None,
        place: int,
        result: int,
        pending: list[State],
    ) -> None:
        # Marked stacks discard loops on the way back to the last call.
        if frame is None:
            pending.append((place + 1) << 1 | result)
        elif frame.kind is FrameKind.CALL or not self.marks_loops:
            self._branch(place, frame.position)
            level.exits.add((_Leaving.GOING_ON, frame.position, result))
        else:
            level.exits.add((_Leaving.RETURNING, place, result))

    def _loop_end(
        self,
        level: _Level,
        frame: Frame | None,
        place: int,
        result: int,
        pending: list[State],
    ) -> None:
        calls = frame is not None and frame.kind is FrameKind.CALL
        if frame is None or (calls and self.marks_loops):
            pending.append((place + 1) << 1 | result)
            return

        self._branch(place, frame.position)
        pending.append(frame.position << 1 | result)
        if frame.kind is not FrameKind.ENDLESS_LOOP:
            level.exits.add((_Leaving.GOING_ON, place + 1, result))

    def _branch(self, place: int, target: int) -> None:
        if self.branching[place] and (
            target != place + 1 or target == self.jumps_to[place]
        ):
            self.branches.add((place, target))

    #
    # Reaches
    #

    def _reach_of(self, level: _Level) -> _Reach:
        reach = _Reach(set(), 0, set(), set())
        pending = [level]
        seen: set[Key] = set()
        while pending:
            current = pending.pop()
            reach.places |= current.places
            reach.fins |= current.fins
            reach.opens |= current.opens
            reach.executed.update(
                place
                for place in current.places
                if not self.conditional[place] or (place << 1 | 1) in current.states
            )
            for key in current.children:
                if key not in seen:
                    seen.add(key)
                    pending.append(self.levels[key])

        return reach

    def opens_in(self, key: Key) -> bool:
        opens = self.opening.get(key)
        if opens is None:
            level = self.level(key)
            opens = bool(level.opens) or any(map(self.opens_in, level.children))
            self.opening[key] = opens

        return opens

    #
    # Moves, for _Reopening
    #

    def moves(
        self, frame: Frame | None, depth: int, place: int, results: int
    ) -> tuple[list[int], list[Exit]]:
        going: list[int] = []
        exits: list[Exit] = []
        what = self.does[place]
        conditional = self.conditional[place]
        if conditional and results & FALSE:
            going.append(place + 1)

        running = results & TRUE if conditional else results
        if not running or what is _Does.FIN:
            return going, exits

        if what in (_Does.NEXT, _Does.COMPARE, _Does.OPEN):
            going.append(place + 1)
        elif what is _Does.JUMP:
            going.append(self.targets[place])
        elif what is _Does.CALL or what is _Does.LOOP_START:
            if depth < self.depth:
                kind = self.loops.get(place, FrameKind.CALL)
                frame_after = Frame(place + 1, kind)
                for result in _results(running):
                    key = (frame_after, depth + 1, result)
                    for leaving, where, _ in self.level(key).exits:
                        if leaving is _Leaving.GOING_ON:
                            going.append(where)
                        else:
                            self._moved_back(frame, where, going, exits)
            else:
                going.append(place + 1)
        elif what is _Does.RET:
            self._moved_back(frame, place, going, exits)
        elif frame is None or (frame.kind is FrameKind.CALL and self.marks_loops):
            # loop_end without a loop to repeat
            going.append(place + 1)
        else:
            going.append(frame.position)
            if frame.kind is not FrameKind.ENDLESS_LOOP:
                exits.append((_Leaving.GOING_ON, place + 1, 0))

        return going, exits

    def _moved_back(
        self, frame: Frame | None, place: int, going: list[int], exits: list[Exit]
    ) -> None:
        if frame is None:
            going.append(place + 1)
        elif frame.kind is FrameKind.CALL or not self.marks_loops:
            exits.append((_Leaving.GOING_ON, frame.position, 0))
        else:
            exits.append((_Leaving.RETURNING, place, 0))


_SIMPLE: dict[int, _Does] = {
    Opcode.RET: _Does.RET,
    Opcode.LOOP_START: _Does.LOOP_START,
    Opcode.LOOP_END: _Does.LOOP_END,
    Opcode.FIN: _Does.FIN,
}


#
# Tracks that are opened again
#


Annotated = tuple[Frame, int, int] | int
Chain = tuple[Annotated, "Chain | None"]


@dataclass(slots=True)
class _Openers:
    count: int = 0
    only: tuple[int, Chain, int] | None = None


class _Reopening:
    def __init__(
        self, levels: _Levels, tracks: dict[int, tuple[_Level, _Reach]]
    ) -> None:
        self.levels = levels
        self.tracks = tracks
        self.openers: dict[int, _Openers] = {}
        self.cycles: dict[int, bool] = {}
        self.results: dict[Annotated, dict[int, int]] = {}
        for track, (root, reach) in tracks.items():
            if reach.opens:
                self._count(track, root)

    def reopened(self) -> set[int]:
        reopened: set[int] = set()
        while True:
            more = {
                track
                for track in self.openers
                if track not in reopened and self._again(track, reopened)
            }
            if not more:
                return reopened

            reopened |= more

    def _again(self, track: int, reopened: set[int]) -> bool:
        openers = self.openers[track]
        if openers.only is None:
            return True

        opener, chain, place = openers.only
        if opener in reopened:
            return True

        if track not in self.cycles:
            self.cycles[track] = self._on_cycle(chain, place)

        return self.cycles[track]

    def _count(self, track: int, root: _Level) -> None:
        levels = self.levels
        top: Chain = (track, None)
        for place in root.opens:
            self._opener(track, top, place, 1)

        layer: dict[Annotated, tuple[int, Chain]] = {}
        self._children(root.children, top, 1, layer)
        while layer:
            deeper: dict[Annotated, tuple[int, Chain]] = {}
            for annotated, (count, below) in layer.items():
                assert not isinstance(annotated, int)
                frame, depth, results = annotated
                keys = [(frame, depth, result) for result in _results(results)]
                if not any(map(levels.opens_in, keys)):
                    continue

                chain: Chain = (annotated, below)
                started = [levels.level(key) for key in keys]
                for place in set().union(*(level.opens for level in started)):
                    self._opener(track, chain, place, count)

                children = set().union(*(level.children for level in started))
                self._children(children, chain, count, deeper)

            layer = deeper

    @staticmethod
    def _children(
        keys: set[Key],
        chain: Chain,
        count: int,
        layer: dict[Annotated, tuple[int, Chain]],
    ) -> None:
        results: dict[tuple[Frame, int], int] = {}
        for frame, depth, result in keys:
            results[frame, depth] = results.get((frame, depth), 0) | 1 << result

        for (frame, depth), started in results.items():
            annotated = (frame, depth, started)
            known, below = layer.get(annotated, (0, chain))
            layer[annotated] = (min(known + count, 2), below)

    def _opener(self, track: int, chain: Chain, place: int, count: int) -> None:
        opened = self.levels.opened[place]
        if opened == track:
            return

        openers = self.openers.setdefault(opened, _Openers())
        openers.count = min(openers.count + count, 2)
        openers.only = (track, chain, place) if openers.count == 1 else None

    def _on_cycle(self, chain: Chain, place: int) -> bool:
        stack: list[Annotated] = []
        link: Chain | None = chain
        while link is not None:
            stack.append(link[0])
            link = link[1]

        stack.reverse()
        top = len(stack) - 1

        landing: dict[int, set[int]] = {}
        going, exits = self._moves(stack[top], top, place)
        seen, more = self._walk(stack[top], top, going)
        if place in seen:
            return True

        self._land(stack, top, exits + more, landing)
        for depth in reversed(range(top)):
            seen, exits = self._walk(stack[depth], depth, list(landing.get(depth, ())))
            above = stack[depth + 1]
            assert not isinstance(above, int)
            if above[0].position - 1 in seen:
                return True

            self._land(stack, depth, exits, landing)

        return False

    def _land(
        self,
        stack: list[Annotated],
        depth: int,
        exits: list[Exit],
        landing: dict[int, set[int]],
    ) -> None:
        for leaving, place, _ in exits:
            if leaving is _Leaving.GOING_ON:
                landing.setdefault(depth - 1, set()).add(place)
                continue

            below = depth - 1
            while below > 0:
                annotated = stack[below]
                assert not isinstance(annotated, int)
                frame = annotated[0]
                if frame.kind is FrameKind.CALL or not self.levels.marks_loops:
                    landing.setdefault(below - 1, set()).add(frame.position)
                    break

                below -= 1
            else:
                landing.setdefault(0, set()).add(place + 1)

    def _walk(self, annotated: Annotated, depth: int, starts: list[int]) -> tuple[set[int], list[Exit]]:
        seen: set[int] = set()
        exits: list[Exit] = []
        pending = starts
        while pending:
            place = pending.pop()
            if place not in seen:
                seen.add(place)
                going, leaving = self._moves(annotated, depth, place)
                pending += going
                exits += leaving

        return seen, exits

    def _moves(self, annotated: Annotated, depth: int, place: int) -> tuple[list[int], list[Exit]]:
        results = self._results(annotated).get(place, 0)
        if not results:
            return [], []

        frame = None if isinstance(annotated, int) else annotated[0]
        return self.levels.moves(frame, depth, place, results)

    def _results(self, annotated: Annotated) -> dict[int, int]:
        known = self.results.get(annotated)
        if known is not None:
            return known

        if isinstance(annotated, int):
            states = self.tracks[annotated][0].states
        else:
            frame, depth, started = annotated
            states = set().union(
                *(
                    self.levels.level((frame, depth, result)).states
                    for result in _results(started)
                )
            )

        results: dict[int, int] = {}
        for state in states:
            results[state >> 1] = results.get(state >> 1, 0) | 1 << (state & 1)

        self.results[annotated] = results
        return results


def _results(bits: int) -> list[int]:
    return [result for result in (0, 1) if bits >> result & 1]
