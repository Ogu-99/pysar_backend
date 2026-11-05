"""Describe the reachable branches and tracks of a SEQ program.

flow_of() builds a SequenceFlow from an entry point. Positions are indexes into Sequence.commands.
by_lines() converts those indexes to the line numbers of an MML listing for editor displays.
"""

import enum
from collections.abc import Mapping
from dataclasses import dataclass, replace

from pysar_core.sequence import levels
from pysar_core.sequence.bytecode import Sequence
from pysar_core.sequence.code_flow import is_simple
from pysar_core.sequence.commands import Command, Data, Jump, Opcode, OpenTrack
from pysar_core.sequence.starts import start_of


class Branch(enum.Enum):
    JUMP = "jump"
    CALL = "call"
    RETURN = "return"
    LOOP = "loop"
    OPEN_TRACK = "open_track"


@dataclass(frozen=True, slots=True)
class Edge:
    source: int
    target: int
    branch: Branch
    conditional: bool = False
    track: int | None = None


@dataclass(frozen=True, slots=True)
class SequenceFlow:
    tracks: dict[int, frozenset[int]]
    edges: frozenset[Edge]

    def runs(self, place: int) -> bool:
        return place in self.tracks


def flow_of(
    sequence: Sequence, start: str | Command, positions: Mapping[Command | Data, int] | None = None
) -> SequenceFlow:
    if positions is None:
        positions = sequence.positions()

    first, _ = start_of(sequence, start, None, positions)
    dialect = sequence.dialect
    commands = sequence.commands
    followed = levels.follow(commands, positions, dialect.call_stack_depth, dialect.marks_loops, first)
    edges = set()
    for source, target in followed.branches:
        command = commands[source]
        assert isinstance(command, Command)
        branch = _branch(command)
        assert branch is not None
        edges.add(Edge(source, target, branch, command.conditional))

    for place in followed.opens:
        command = commands[place]
        assert isinstance(command, OpenTrack) and command.target is not None
        target = positions[command.target]
        branch = Branch.OPEN_TRACK
        edges.add(Edge(place, target, branch, command.conditional, command.track))

    return SequenceFlow(followed.tracks, frozenset(edges))


def by_lines(flow: SequenceFlow, lines: list[int]) -> SequenceFlow:
    tracks = {lines[place]: numbers for place, numbers in flow.tracks.items()}
    edges = frozenset(replace(edge, source=lines[edge.source], target=lines[edge.target]) for edge in flow.edges)
    return SequenceFlow(tracks, edges)


def _branch(command: Command) -> Branch | None:
    if isinstance(command, Jump):
        return Branch.CALL if command.opcode == Opcode.CALL else Branch.JUMP

    if is_simple(command, Opcode.RET):
        return Branch.RETURN

    if is_simple(command, Opcode.LOOP_END):
        return Branch.LOOP

    return None
