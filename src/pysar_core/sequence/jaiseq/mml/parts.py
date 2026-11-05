"""Collect the JaiSeq items reachable from one entry point.

part_of() follows command flow and includes referenced data or tables. It preserves the sequence's original item order
for partial MML listings. Referenced items can be shared with other entry points.
"""

from collections.abc import Mapping

from pysar_core.sequence.commands import Command, Data
from pysar_core.sequence.jaiseq.bytecode import Sequence, ends_flow, references_of
from pysar_core.sequence.jaiseq.commands import Item
from pysar_core.sequence.jaiseq.flow import flow_of
from pysar_core.sequence.jaiseq.listing import reached


def part_of(sequence: Sequence, start: str | Command, positions: Mapping[Item, int] | None = None) -> list[Item]:
    if positions is None:
        positions = sequence.positions()

    found = reached(sequence, start, positions)
    flow = flow_of(sequence, start, positions)
    commands = sequence.commands
    waiting: list[Item] = [commands[place] for place in flow.tracks]
    while waiting:
        item = waiting.pop()
        if item in found:
            continue

        found.add(item)
        waiting += references_of(item)

    for item in list(found):
        if not isinstance(item, Command) or ends_flow(item, sequence.dialect):
            continue

        place = positions[item] + 1
        while place < len(commands) and isinstance(commands[place], Data):
            found.add(commands[place])
            place += 1

    return [commands[place] for place in sorted(positions[item] for item in found)]
