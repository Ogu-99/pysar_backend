"""Read JaiSeq MML with scoped labels and line diagnostics.

from_mml() returns a sequence or raises MmlError containing the collected mistakes. read_listing() also maps each item
to its source line. Entry labels remain stored while local labels only resolve references within the text.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from pysar_core.errors import MmlError
from pysar_core.sequence.commands import Command
from pysar_core.sequence.jaiseq.bytecode import Sequence
from pysar_core.sequence.jaiseq.commands import Instruction, Item, JumpTable
from pysar_core.sequence.jaiseq.dialect import JAUDIO2, JaiDialect, Points
from pysar_core.sequence.jaiseq.mml.commands import CommandReader, Read
from pysar_core.sequence.mml.commands import Mistake

_LABEL = re.compile(r"(::)?([^\s:,]+):")
_COMMENT = re.compile(r";|(?:^|\s)#")
_LINE_BREAK = re.compile(r"\r\n|\r|\n")
_NOT_CODE = re.compile(r"[^\t\x20-\x7e]")
_WHAT = {Points.CODE: "code", Points.JUMP_TABLE: "a table", Points.DATA: "an item"}


@dataclass(frozen=True, slots=True)
class ReadListing:
    sequence: Sequence
    lines: list[int]


def from_mml(text: str, dialect: JaiDialect = JAUDIO2) -> Sequence:
    return read_listing(text, dialect).sequence


def read_listing(text: str, dialect: JaiDialect = JAUDIO2) -> ReadListing:
    parser = _Parser(dialect, CommandReader(dialect))
    parser.read(lines_of(text))
    return ReadListing(parser.finish(), parser.lines)


def lines_of(text: str) -> list[str]:
    return _LINE_BREAK.split(text) if "\r" in text else text.split("\n")


def code_of(line: str) -> str:
    if ";" not in line and "#" not in line:
        return line

    if '"' not in line:
        return _COMMENT.split(line, maxsplit=1)[0]

    # Comment markers inside printf strings are literal bytes.
    quoted = False
    previous = " "
    position = 0
    while position < len(line):
        character = line[position]
        if quoted:
            if character == "\\":
                position += 1
            elif character == '"':
                quoted = False
        elif character == '"':
            quoted = True
        elif character == ";" or (character == "#" and previous.isspace()):
            return line[:position]

        previous = character
        position += 1

    return line


_BROKEN: Command = Instruction()


@dataclass(slots=True)
class _Label:
    name: str
    line: int
    stored: bool
    item: Item | None = None


@dataclass(slots=True)
class _Reference:
    item: Item
    index: int
    name: str
    points: Points
    # Local label lookup uses the enclosing entry-point name.
    scope: str
    line: int


@dataclass(slots=True)
class _Parser:
    dialect: JaiDialect
    commands: CommandReader
    items: list[Item] = field(default_factory=list)
    # Keep source lines aligned with items for editor diagnostics.
    lines: list[int] = field(default_factory=list)
    mistakes: list[tuple[int, str]] = field(default_factory=list)
    # Stored labels are global. Local labels are keyed by their entry-point scope.
    stored: dict[str, _Label] = field(default_factory=dict)
    local: dict[str, dict[str, _Label]] = field(default_factory=dict)
    # The latest entry label defines the scope of subsequent local labels.
    scope: str = ""
    # Adjacent labels all name the next item.
    waiting: list[_Label] = field(default_factory=list)
    references: list[_Reference] = field(default_factory=list)
    table: JumpTable | None = None

    def read(self, lines: Iterable[str]) -> None:
        read_item = self.commands.read
        mistakes = self.mistakes
        for number, line in enumerate(lines, start=1):
            code = code_of(line)
            if not (code.isascii() and code.isprintable()):
                found = _NOT_CODE.search(code)
                if found is not None:
                    mistakes.append((number, _not_code(found.group())))
                    self._name_waiting_labels(_BROKEN)
                    continue

            code = code.strip()
            if not code:
                continue

            label = _LABEL.fullmatch(code) if code[-1] == ":" else None
            try:
                if label is not None:
                    forced, name = label.groups()
                    self._declare(name, number, forced is not None)
                    continue

                read = read_item(code)
            except Mistake as mistake:
                mistakes.append((number, str(mistake)))
                # Bind broken items to a sentinel to avoid a second error at each label reference.
                if label is None:
                    self._name_waiting_labels(_BROKEN)

                continue

            self._add(read, number)

    def _add(self, read: Read, line: int) -> None:
        item = read.item
        references = read.references
        if isinstance(item, JumpTable) and self.table is not None and not self.waiting:
            # Consecutive table lines append entries to the same table.
            table = self.table
            shift = len(table.targets)
            table.targets += item.targets
            references = [(index + shift, name, points) for index, name, points in references]
            item = table
        else:
            self._name_waiting_labels(item)
            self.items.append(item)
            self.lines.append(line)
            self.table = item if isinstance(item, JumpTable) else None

        self.references += [
            _Reference(item, index, name, points, self.scope, line) for index, name, points in references
        ]

    def finish(self) -> Sequence:
        for label in self.waiting:
            self.mistakes.append((label.line, f"no item follows label {label.name!r}"))

        for reference in self.references:
            try:
                self._resolve(reference)
            except Mistake as mistake:
                self.mistakes.append((reference.line, str(mistake)))

        labels: dict[str, Command] = {}
        for label in self.stored.values():
            if isinstance(label.item, Command):
                labels[label.name] = label.item
            elif label.item is not None:
                self.mistakes.append((label.line, f"entry point {label.name!r} refers to data instead of code"))

        if self.mistakes:
            raise MmlError(sorted(self.mistakes))

        return Sequence(self.items, labels, self.dialect)

    def _declare(self, name: str, line: int, forced: bool) -> None:
        stored = forced or not name.startswith("_")
        label = _Label(name, line, stored)
        if stored:
            if name in self.stored:
                raise Mistake(f"label {name!r} is declared twice")

            self.stored[name] = label
            self.scope = name
        else:
            scoped = self.local.setdefault(name, {})
            if self.scope in scoped:
                raise Mistake(f"label {name!r} is declared twice")

            scoped[self.scope] = label

        self.waiting.append(label)
        self.table = None

    def _name_waiting_labels(self, item: Item) -> None:
        for label in self.waiting:
            label.item = item

        self.waiting.clear()

    def _resolve(self, reference: _Reference) -> None:
        target = self._find(reference)
        name = reference.name
        if target is _BROKEN:
            return

        if reference.points is Points.CODE and not isinstance(target, Command):
            raise Mistake(f"label {name!r} names {_kind(target)}, expected code")

        if reference.points is Points.JUMP_TABLE and not isinstance(target, JumpTable):
            raise Mistake(f"label {name!r} names {_kind(target)}, expected a table")

        item = reference.item
        if isinstance(item, JumpTable):
            assert isinstance(target, Command)
            item.targets[reference.index] = target
        elif isinstance(item, Instruction):
            operands = list(item.operands)
            operands[reference.index] = target
            item.operands = tuple(operands)

    def _find(self, reference: _Reference) -> Item:
        name = reference.name
        label = None
        if name.startswith("::"):
            label = self.stored.get(name[2:])
        elif name.startswith("_") and name in self.local:
            scoped = self.local[name]
            label = scoped.get(reference.scope)
            if label is None and len(scoped) > 1:
                raise Mistake(f"label {name!r} is ambiguous. Use ::{name} to select the stored label")

            if label is None:
                label = next(iter(scoped.values()))
        else:
            label = self.stored.get(name)

        if label is None or label.item is None:
            raise Mistake(f"no label named {name!r}")

        return label.item


def _kind(item: Item) -> str:
    if isinstance(item, JumpTable):
        return "a table"

    return "code" if isinstance(item, Command) else "data"


def _not_code(character: str) -> str:
    return f"expected ASCII outside comments, got {character!r}"


__all__ = ["ReadListing", "code_of", "from_mml", "lines_of", "read_listing"]
