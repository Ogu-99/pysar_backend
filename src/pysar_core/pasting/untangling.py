"""Give opened SEQ tracks separate copies of shared code.

untangled() duplicates reachable commands for each track start. Bank lowering uses the result when tracks need different
program selections at a shared command. Blocks must end explicitly to prevent fallthrough into another track's copy.
"""

import copy
from dataclasses import replace

from pysar_core.pasting.rewriting import copied
from pysar_core.pasting.sequences import Played
from pysar_core.sequence.bytecode import Sequence
from pysar_core.sequence.code_flow import FIRST_TRACK, Code, Flow, follow
from pysar_core.sequence.commands import Command, Data, Jump, OpenTrack, ends_flow
from pysar_core.sequence.events import Event, TrackStart

_Copies = dict[int, dict[int, Command]]


def untangled(played: Played) -> Played | None:
    """Copy shared code per opened track. Return None if a block has implicit fallthrough."""
    runs = _runs(follow(Code.of(played.code, (), ())))
    opened = sorted(track for track in runs if track != FIRST_TRACK)
    commands, labels = copied(played.code)
    if not opened or not _ends(commands):
        return None

    copies = {track: _copies(commands, runs[track]) for track in opened}
    for own in copies.values():
        for each in own.values():
            _repoint(each, own, copies)

    for command in commands:
        if isinstance(command, Command):
            _repoint(command, {}, copies)

    laid_out = list(commands)
    for track in opened:
        runs_own: list[Command | Data] = [copies[track][id(commands[index])] for index in runs[track]]
        if not _ends(runs_own):
            return None

        laid_out += runs_own

    pairs = zip(played.code.commands, commands, strict=True)
    copied_as = {id(old): new for old, new in pairs if isinstance(new, Command)}
    events = [_started(event, copied_as, copies) for event in played.events]
    sequence = Sequence(laid_out, labels, played.code.dialect)
    return Played(sequence, played.label, played.instruments, events)


def _runs(flow: Flow) -> dict[int, list[int]]:
    runs: dict[int, set[int]] = {}
    for track, index, _ in flow.edges:
        runs.setdefault(track, set()).add(index)

    return {track: sorted(indices) for track, indices in runs.items()}


def _copies(commands: list[Command | Data], indices: list[int]) -> dict[int, Command]:
    return {
        id(command): copy.copy(command)
        for command in (commands[index] for index in indices)
        if isinstance(command, Command)
    }


def _repoint(command: Command, own: dict[int, Command], copies: _Copies) -> None:
    if isinstance(command, OpenTrack) and command.target is not None:
        opened = copies.get(command.track, {})
        command.target = opened.get(id(command.target), command.target)
    elif isinstance(command, Jump) and command.target is not None:
        command.target = own.get(id(command.target), command.target)


def _ends(commands: list[Command | Data]) -> bool:
    last = commands[-1] if commands else None
    return isinstance(last, Command) and ends_flow(last)


def _started(event: Event, copied_as: dict[int, Command], copies: _Copies) -> Event:
    if not isinstance(event, TrackStart):
        return event

    started = copied_as.get(id(event.command))
    if started is not None and event.track in copies:
        started = copies[event.track].get(id(started), started)

    return event if started is None else replace(event, command=started)
