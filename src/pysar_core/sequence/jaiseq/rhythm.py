"""Recognize JaiSeq tracks controlled by game rhythm events.

looks_rhythmic() inspects reachable child-track code for the port protocol used by rhythm music. This is a structural
heuristic for choosing playback behavior. It does not execute game callbacks.
"""

from collections.abc import Mapping

from pysar_core.sequence.commands import Command
from pysar_core.sequence.jaiseq.bytecode import Sequence, ends_flow, references_of
from pysar_core.sequence.jaiseq.commands import Instruction, Item, Note, Opcode
from pysar_core.sequence.jaiseq.dialect import Points
from pysar_core.sequence.jaiseq.tracks import track_number

CHORD_TRACK = track_number((0, 0))
CHORD_PATH = (0, 0)

BEAT_KEYS = frozenset({0x18, 0x19, 0x1A, 0x1B, 0x1E})
BEAT_KINDS = 2

_PARAMETERS = frozenset({Opcode.PARAM_E, Opcode.PARAM_I, Opcode.PARAM_EI, Opcode.PARAM_II})


def looks_rhythmic(sequence: Sequence, start: str | Command, positions: Mapping[Item, int] | None = None) -> bool:
    if positions is None:
        positions = sequence.positions()

    code = _track_code(sequence, start, CHORD_PATH, positions)
    if code is None:
        return False

    if any(isinstance(item, Instruction) and item.opcode in _PARAMETERS for item in code):
        return False

    keys = {item.key for item in code if isinstance(item, Note)}
    return len(keys & BEAT_KEYS) >= BEAT_KINDS


def _track_code(
    sequence: Sequence, start: str | Command, path: tuple[int, ...], positions: Mapping[Item, int]
) -> list[Command] | None:
    command = sequence.labels.get(start) if isinstance(start, str) else start
    if command is None:
        return None

    code, opened = _code_from(sequence, command, positions)
    for index in path:
        child = opened.get(index)
        if child is None:
            return None

        code, opened = _code_from(sequence, child, positions)

    return code


def _code_from(
    sequence: Sequence, start: Command, positions: Mapping[Item, int]
) -> tuple[list[Command], dict[int, Command]]:
    commands = sequence.commands
    reached: list[Command] = []
    seen: set[Command] = set()
    opened: dict[int, Command] = {}
    waiting = [start]
    while waiting:
        index = positions.get(waiting.pop())
        while index is not None and index < len(commands):
            item = commands[index]
            if not isinstance(item, Command) or item in seen:
                break

            seen.add(item)
            reached.append(item)
            waiting += _branches(sequence, item, opened)
            if ends_flow(item, sequence.dialect):
                break

            index += 1

    return reached, opened


def _branches(sequence: Sequence, command: Command, opened: dict[int, Command]) -> list[Command]:
    if not isinstance(command, Instruction):
        return []

    targets = [target for target in references_of(command) if isinstance(target, Command)]
    if command.opcode == Opcode.OPEN_TRACK:
        child = command.operands[0]
        if isinstance(child, int) and targets:
            opened.setdefault(child, targets[0])

        return []

    points = sequence.dialect.info(command.opcode).points
    if points is Points.JUMP_TABLE:
        return [
            target for table in references_of(command) for target in references_of(table) if isinstance(target, Command)
        ]

    return targets if points is Points.CODE else []
