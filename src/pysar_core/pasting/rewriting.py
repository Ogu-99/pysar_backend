"""Replace SEQ commands and repair references to them.

copied() duplicates commands and labels together. rewritten() applies replacements to those copies and redirects jumps
and track starts. Removing a command redirects references to the next command when one exists.
"""

import copy
from dataclasses import replace

from pysar_core.pasting.sequences import Played
from pysar_core.sequence.bytecode import Sequence
from pysar_core.sequence.commands import Command, Data, Jump, OpenTrack
from pysar_core.sequence.events import Event, TrackStart

Replacements = dict[int, list[Command | Data]]


def copied(sequence: Sequence) -> tuple[list[Command | Data], dict[str, Command]]:
    """Copy commands and labels together to preserve references within the copy."""
    return copy.deepcopy((sequence.commands, sequence.labels))


def rewritten(
    played: Played, commands: list[Command | Data], labels: dict[str, Command], replacements: Replacements
) -> Played | None:
    """Apply replacements to copied commands and labels.

    Args:
        commands: Mutable copies returned by copied(). References inside these commands are updated.
        labels: Mutable labels returned by copied(). Their command references are updated.

    Returns:
        Rewritten code with updated track-start events. None means a referenced command has no replacement target.
    """
    targets: dict[int, Command | None] = {}
    following: Command | None = None
    for index in reversed(range(len(commands))):
        command = commands[index]
        replacement = replacements.get(index, [command])
        if replacement:
            first = replacement[0]
            following = first if isinstance(first, Command) else None

        targets[id(command)] = following

    rewritten_commands = [each for index, command in enumerate(commands) for each in replacements.get(index, [command])]
    for command in rewritten_commands:
        if isinstance(command, Jump | OpenTrack) and command.target is not None:
            command.target = targets.get(id(command.target), command.target)
            if command.target is None:
                return None

    for label, command in labels.items():
        moved = targets[id(command)]
        if moved is None:
            return None

        labels[label] = moved

    pairs = zip(played.code.commands, commands, strict=True)
    starts = {id(old): targets[id(copied_command)] for old, copied_command in pairs}
    return Played(
        Sequence(rewritten_commands, labels, played.code.dialect),
        played.label,
        played.instruments,
        [_started(event, starts) for event in played.events],
    )


def _started(event: Event, starts: dict[int, Command | None]) -> Event:
    if not isinstance(event, TrackStart):
        return event

    command = starts.get(id(event.command))
    return event if command is None else replace(event, command=command)
