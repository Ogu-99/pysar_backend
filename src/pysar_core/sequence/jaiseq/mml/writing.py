"""Write JaiSeq MML with stable labels and source-line mappings.

to_mml() writes a whole sequence. listing() also reports each item's line. part_listing() writes selected reachable
items while retaining the names needed to reconnect their references.
"""

import re
from collections.abc import Callable, Collection, Mapping
from collections.abc import Sequence as Sequence_

from pysar_core.errors import WriteError
from pysar_core.sequence.commands import Command, Data
from pysar_core.sequence.jaiseq.bytecode import Sequence, command_offsets, known_layout, references_of
from pysar_core.sequence.jaiseq.commands import Item, JumpTable
from pysar_core.sequence.jaiseq.mml.items import ItemWriter
from pysar_core.sequence.mml import Listing

INDENT = " " * 4
_LABEL_NAME = re.compile(r"(?!#)[!-+\--9<-~]+")
START_LABEL = "start"


class _Names:
    def __init__(
        self,
        sequence: Sequence,
        entry: tuple[Command, str] | None,
        written: set[Item] | None,
        shown: Sequence_[Item],
        offset_of: Callable[[Item], int | None],
    ) -> None:
        self.declarations: dict[Item, list[str]] = {}
        self.names: dict[Item, str] = {}
        labels = [(name, command) for name, command in sequence.labels.items() if written is None or command in written]
        self._taken = {name for name, _ in labels}
        if entry is not None and all(command is not entry[0] for _, command in labels):
            labels.insert(0, (self._free(entry[1]), entry[0]))

        for name, command in labels:
            if not _LABEL_NAME.fullmatch(name):
                raise WriteError(f"label {name!r} cannot be represented in MML")

            label = f"::{name}" if name.startswith("_") else name
            self.declarations.setdefault(command, []).append(f"{label}:")
            self.names.setdefault(command, label)

        pointed = [target for item in shown for target in references_of(item)]
        tables = [item for item in shown if isinstance(item, JumpTable)]
        for target in [*pointed, *tables]:
            if target in self.names:
                continue

            offset = offset_of(target)
            if offset is None:
                continue

            name = self._free(f"_{_letter(target)}_{offset:06X}")
            self.declarations[target] = [f"{name}:"]
            self.names[target] = name

    def name_of(self, item: Item) -> str:
        name = self.names.get(item)
        if name is None:
            raise WriteError("address target is absent from the sequence")

        return name

    def _free(self, name: str) -> str:
        while name in self._taken:
            name += "_"

        self._taken.add(name)
        return name


def to_mml(sequence: Sequence) -> str:
    return listing(sequence).text


def listing(sequence: Sequence) -> Listing:
    offsets = _offsets(sequence)
    places = dict(zip(sequence.commands, offsets, strict=True))
    return _listed(sequence, None, None, places.get)


def part_listing(
    sequence: Sequence, start: str | Command, items: Collection[Item], positions: Mapping[Item, int] | None = None
) -> Listing:
    command = sequence.labels[start] if isinstance(start, str) else start
    if positions is None:
        positions = sequence.positions()

    offsets = _offsets(sequence)
    found = positions

    def offset_of(item: Item) -> int | None:
        place = found.get(item)
        return None if place is None else offsets[place]

    places = sorted(positions[item] for item in items)
    return _listed(sequence, places, (command, START_LABEL), offset_of)


def _offsets(sequence: Sequence) -> list[int]:
    laid_out = known_layout(sequence)
    return laid_out[2] if laid_out is not None else command_offsets(sequence)


def _listed(
    sequence: Sequence,
    places: list[int] | None,
    entry: tuple[Command, str] | None,
    offset_of: Callable[[Item], int | None],
) -> Listing:
    commands = sequence.commands
    order: Sequence_[int] = range(len(commands)) if places is None else places
    shown = commands if places is None else [commands[place] for place in places]
    written = None if places is None else set(shown)
    names = _Names(sequence, entry, written, shown, offset_of)
    writer = ItemWriter(sequence.dialect, names.name_of)
    lines: list[str] = []
    numbers = [0] * len(commands)
    after_item = False
    previous = -1
    for place in order:
        if place != previous + 1:
            numbers[previous + 1 : place] = [len(lines) + 1] * (place - previous - 1)
            after_item = False

        item = commands[place]
        declarations = names.declarations.get(item)
        if declarations:
            if lines:
                lines.append("")

            lines += declarations
        elif not after_item and lines:
            lines.append("")

        numbers[place] = len(lines) + 1
        lines += [INDENT + line for line in writer.lines(item)]
        after_item = True
        previous = place

    rest = len(commands) - previous - 1
    numbers[previous + 1 :] = [len(lines) + 1] * rest
    return Listing("".join(f"{line}\n" for line in lines), numbers)


def _letter(item: Item) -> str:
    if isinstance(item, JumpTable):
        return "T"

    return "D" if isinstance(item, Data) else "L"
