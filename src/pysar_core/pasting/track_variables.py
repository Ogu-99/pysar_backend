"""Replace SEQ track variables with unused sequence variables.

sequence_variables() reserves separate variable slots for each track on targets without track variables.
Shared subroutines are copied when their callers need different variable numbers. The source code is left unchanged.
"""

from collections.abc import Iterable
from dataclasses import replace
from typing import TypeGuard

from pysar_core.pasting.rewriting import copied
from pysar_core.pasting.sequences import Played
from pysar_core.sequence.bytecode import Sequence
from pysar_core.sequence.commands import (
    Argument,
    Command,
    Data,
    ExCommand,
    Jump,
    Note,
    Opcode,
    OpenTrack,
    Simple,
    Variable,
    ends_flow,
)
from pysar_core.sequence.events import Event, TrackStart
from pysar_core.sequence.variables import LOCAL_VARIABLES, TRACK_VARIABLES

MAIN_TRACK = 0


def sequence_variables(played: Played) -> Played | None:
    """Allocate distinct sequence variables for each track's private variables.

    Return None when the sequence has too few unused variable slots. Shared code is copied before renaming.
    """
    commands, labels = copied(played.code)
    starts = _track_starts(commands, labels[played.label])
    reached = {track: _reached(commands, targets) for track, targets in starts.items()}
    using = {id(command) for command in commands if _track_variables(command)}
    users = [track for track in sorted(reached) if reached[track] & using]
    if not users:
        return played

    free = [number for number in LOCAL_VARIABLES if number not in _used(commands)]
    renamed: dict[int, dict[int, int]] = {}
    for track in users:
        used = sorted(
            {
                number
                for command in commands
                if id(command) in reached[track] and id(command) in using
                for number in _track_variables(command)
            }
        )
        if len(used) > len(free):
            return None

        renamed[track] = dict(zip(used, free, strict=False))
        free = free[len(used) :]

    first, *others = users
    copies = {track: _copies(commands, reached[track]) for track in others}
    for command in commands:
        if id(command) in reached[first]:
            _rename(command, renamed[first])

    new = list(commands)
    for track, own in copies.items():
        block = list(own.values())
        for command in block:
            _rename(command, renamed[track])

        last = block[-1]
        if isinstance(last, Command) and not ends_flow(last):
            block.append(Simple(Opcode.FIN))

        new += block

    for command in new:
        if isinstance(command, OpenTrack) and command.track in copies:
            assert command.target is not None
            command.target = copies[command.track][id(command.target)]

    running = _running(new, labels[played.label])
    new = [command for command in new if id(command) in running]
    code = Sequence(new, labels, played.code.dialect)
    pairs = zip(played.code.commands, commands, strict=True)
    own_commands = {id(old): own for old, own in pairs}
    events = [_started(event, own_commands, copies) for event in played.events]
    return Played(code, played.label, played.instruments, events)


def _track_starts(commands: list[Command | Data], start: Command) -> dict[int, list[Command]]:
    starts: dict[int, list[Command]] = {MAIN_TRACK: [start]}
    for command in commands:
        if isinstance(command, OpenTrack) and command.target is not None:
            starts.setdefault(command.track, []).append(command.target)

    return starts


def _reached(commands: list[Command | Data], starts: Iterable[Command]) -> set[int]:
    positions = {id(command): index for index, command in enumerate(commands)}
    reached: set[int] = set()
    pending = list(starts)
    while pending:
        index = positions[id(pending.pop())]
        while index < len(commands):
            command = commands[index]
            if id(command) in reached or isinstance(command, Data):
                break

            reached.add(id(command))
            if isinstance(command, Jump) and command.target is not None:
                pending.append(command.target)

            if ends_flow(command):
                break

            index += 1

    return reached


def _running(commands: list[Command | Data], start: Command) -> set[int]:
    running: set[int] = set()
    pending = [start]
    while pending:
        reached = _reached(commands, pending)
        running |= reached
        pending = [
            command.target
            for command in commands
            if id(command) in reached
            and isinstance(command, OpenTrack)
            and command.target is not None
            and id(command.target) not in running
        ]

    return running


def _copies(commands: list[Command | Data], reached: set[int]) -> dict[int, Command]:
    copies = {
        id(command): replace(command) for command in commands if isinstance(command, Command) and id(command) in reached
    }
    for each in copies.values():
        if isinstance(each, Jump) and each.target is not None:
            each.target = copies.get(id(each.target), each.target)

    return copies


def _started(event: Event, own: dict[int, Command | Data], copies: dict[int, dict[int, Command]]) -> Event:
    if not isinstance(event, TrackStart):
        return event

    command = own[id(event.command)]
    command = copies.get(event.track, {}).get(id(command), command)
    assert isinstance(command, Command)
    return replace(event, command=command)


def _track_variables(command: Command | Data) -> set[int]:
    return {number for number in _variables(command) if number in TRACK_VARIABLES}


def _used(commands: list[Command | Data]) -> set[int]:
    return {number for command in commands for number in _variables(command)}


def _variables(command: Command | Data) -> set[int]:
    found = set()
    if isinstance(command, ExCommand) and command.variable is not None:
        found.add(command.variable)

    if _prints(command) and isinstance(command.argument, int):
        found.add(command.argument)

    for argument in _arguments(command):
        if isinstance(argument, Variable):
            found.add(argument.number)

    return found


def _prints(command: Command | Data) -> TypeGuard[Simple]:
    return isinstance(command, Simple) and command.opcode == Opcode.PRINTVAR


def _arguments(command: Command | Data) -> list[object]:
    if isinstance(command, Simple):
        return [command.argument, command.time]

    if isinstance(command, ExCommand):
        return [command.argument]

    if isinstance(command, Note):
        return [command.length]

    return []


def _rename(command: Command | Data, numbers: dict[int, int]) -> None:
    if isinstance(command, ExCommand):
        if command.variable is not None:
            command.variable = numbers.get(command.variable, command.variable)

        command.argument = _renamed(command.argument, numbers)
    elif isinstance(command, Simple):
        if _prints(command) and isinstance(command.argument, int):
            command.argument = numbers.get(command.argument, command.argument)

        command.argument = _renamed(command.argument, numbers)
        command.time = _renamed(command.time, numbers)
    elif isinstance(command, Note):
        length = _renamed(command.length, numbers)
        assert length is not None
        command.length = length


def _renamed(argument: Argument | None, numbers: dict[int, int]) -> Argument | None:
    if isinstance(argument, Variable) and argument.number in numbers:
        return Variable(numbers[argument.number])

    return argument
