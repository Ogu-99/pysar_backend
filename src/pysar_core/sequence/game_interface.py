"""Find SEQ variables and callbacks used by game code.

game_interface() inspects reachable commands from an entry point. Its result distinguishes variables read by the
sequence from variables it writes. Editors use this information to expose game-controlled playback settings.
"""

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import ClassVar, Self

from pysar_core.sequence import levels
from pysar_core.sequence.bytecode import Sequence
from pysar_core.sequence.commands import (
    COMPARING_EX_OPCODES,
    Argument,
    Command,
    Data,
    ExCommand,
    ExOpcode,
    Note,
    Simple,
    Variable,
)
from pysar_core.sequence.starts import start_of

WRITING: frozenset[int] = frozenset({ExOpcode.SETVAR, ExOpcode.RANDVAR, ExOpcode.NOTVAR})
READING: frozenset[int] = frozenset(COMPARING_EX_OPCODES)
CHANGING = frozenset(range(ExOpcode.ADDVAR, ExOpcode.MODVAR + 1)) - WRITING


@dataclass(frozen=True, slots=True)
class GameInterface:
    tracks: frozenset[int]
    reads: frozenset[int]
    writes: frozenset[int]
    calls_game: bool
    CALL: ClassVar[str] = "userproc"

    def lost_from(self, before: Self) -> list[str]:
        lost = []
        if tracks := before.tracks - self.tracks:
            lost.append(f"playing {self.tracks_text(tracks)}")

        if reads := before.reads - self.reads:
            lost.append(f"reading {self.values_text(reads)}")

        if writes := before.writes - self.writes:
            lost.append(f"writing {self.values_text(writes)}")

        if before.calls_game and not self.calls_game:
            lost.append(f"running {self.CALL}")

        return lost

    def reserved(self, flags: int) -> frozenset[int]:
        return frozenset(track for track in self.tracks if flags >> track & 1)

    def tracks_text(self, tracks: Iterable[int]) -> str:
        return numbered("track", tracks)

    def values_text(self, values: Iterable[int]) -> str:
        return numbered("variable", values)


def game_interface(
    sequence: Sequence, start: str | Command, positions: Mapping[Command | Data, int] | None = None
) -> GameInterface:
    if positions is None:
        positions = sequence.positions()

    first, _ = start_of(sequence, start, None, positions)
    dialect = sequence.dialect
    flow = levels.follow(sequence.commands, positions, dialect.call_stack_depth, dialect.marks_loops, first)
    # Merge each distinct reachability set once.
    tracks: set[int] = set().union(*set(flow.tracks.values()))
    reads: set[int] = set()
    writes: set[int] = set()
    calls_game = False
    for place in flow.executed:
        command = sequence.commands[place]
        if not isinstance(command, ExCommand) and not _reads_variables(command):
            continue

        reads |= _read(command)
        writes |= _written(command)
        if isinstance(command, ExCommand) and command.opcode == ExOpcode.USERPROC:
            calls_game = True

    return GameInterface(frozenset(tracks), frozenset(reads - writes), frozenset(writes - reads), calls_game)


def _reads_variables(command: Command | Data) -> bool:
    if isinstance(command, Note):
        return isinstance(command.length, Variable)

    if isinstance(command, Simple):
        return isinstance(command.argument, Variable) or isinstance(command.time, Variable)

    return False


def _read(command: Command | Data) -> set[int]:
    read = {argument.number for argument in _arguments(command)}
    return read | _variable(command, READING | CHANGING)


def _written(command: Command | Data) -> set[int]:
    return _variable(command, WRITING | CHANGING)


def _variable(command: Command | Data, opcodes: frozenset[int]) -> set[int]:
    if not isinstance(command, ExCommand) or command.variable is None:
        return set()

    return {command.variable} if command.opcode in opcodes else set()


def _arguments(command: Command | Data) -> Iterator[Variable]:
    arguments: list[Argument | None] = []
    if isinstance(command, Note):
        arguments = [command.length]
    elif isinstance(command, Simple):
        arguments = [command.argument, command.time]
    elif isinstance(command, ExCommand):
        arguments = [command.argument]

    for argument in arguments:
        if isinstance(argument, Variable):
            yield argument


def numbered(what: str, numbers: Iterable[int]) -> str:
    names = [str(number) for number in sorted(numbers)]
    if len(names) == 1:
        return f"{what} {names[0]}"

    return f"{what}s {listed(names)}"


def listed(words: list[str]) -> str:
    if len(words) == 1:
        return words[0]

    return f"{', '.join(words[:-1])} and {words[-1]}"
