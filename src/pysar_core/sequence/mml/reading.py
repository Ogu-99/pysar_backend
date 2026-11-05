"""Read SEQ MML with scoped labels and line diagnostics.

from_mml() returns a sequence or raises MmlError containing the collected mistakes. read_listing() also retains the
source line of each command. Stored label indexes preserve archive label ordering through text edits.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from pysar_core.errors import MmlError
from pysar_core.sequence.bytecode import Sequence
from pysar_core.sequence.commands import Command, Data, Jump, Opcode, OpenTrack, Simple
from pysar_core.sequence.dialect import WII, Dialect
from pysar_core.sequence.mml.commands import MAX_NUMBER_LENGTH, CommandReader, Mistake

_LABEL = re.compile(r"(::)?([^\s:,]+):")
_LABEL_INDEX = re.compile(r"@labl-index\s+([0-9]+)", re.IGNORECASE | re.ASCII)
_COMMENT = re.compile(r";|(?:^|\s)#")
_LINE_BREAK = re.compile(r"\r\n|\r|\n")
_NOT_CODE = re.compile(r"[^\t\x20-\x7e]")


@dataclass(frozen=True, slots=True)
class ReadListing:
    sequence: Sequence
    lines: list[int]


def from_mml(text: str, dialect: Dialect = WII) -> Sequence:
    return read_listing(text, dialect).sequence


def read_listing(text: str, dialect: Dialect = WII) -> ReadListing:
    parser = _Parser(dialect, CommandReader(dialect))
    parser.read(_lines(text))
    return ReadListing(parser.finish(), parser.lines)


def _lines(text: str) -> list[str]:
    return _LINE_BREAK.split(text) if "\r" in text else text.split("\n")


_BROKEN = Simple(Opcode.FIN)


@dataclass(slots=True)
class _Label:
    name: str
    line: int
    index: int | None
    command: Command | None = None


@dataclass(slots=True)
class _Reference:
    command: Jump | OpenTrack
    name: str
    scope: str
    line: int


@dataclass(slots=True)
class _Parser:
    dialect: Dialect
    commands: CommandReader
    items: list[Command | Data] = field(default_factory=list)
    lines: list[int] = field(default_factory=list)
    mistakes: list[tuple[int, str]] = field(default_factory=list)
    stored: dict[str, _Label] = field(default_factory=dict)
    local: dict[str, dict[str, _Label]] = field(default_factory=dict)
    scope: str = ""
    waiting: list[_Label] = field(default_factory=list)
    references: list[_Reference] = field(default_factory=list)

    def read(self, lines: Iterable[str]) -> None:
        read_command = self.commands.read
        items, item_lines, mistakes = self.items, self.lines, self.mistakes
        for number, line in enumerate(lines, start=1):
            code = line
            if ";" in line or "#" in line:
                code = _COMMENT.split(line, maxsplit=1)[0]

            if not (code.isascii() and code.isprintable()):
                found = _NOT_CODE.search(code)
                if found is not None:
                    mistakes.append((number, _not_code(found.group())))
                    # Bind waiting labels even when their source line cannot be parsed.
                    self._name_waiting_labels(_BROKEN)
                    continue

            code = code.strip()
            if not code:
                continue

            label = _LABEL.fullmatch(code) if code[-1] == ":" else None
            try:
                if label is not None:
                    forced, name = label.groups()
                    self._declare(name, number, forced is not None, line)
                    continue

                item, target = read_command(code)
                if self.waiting:
                    if not isinstance(item, Command):
                        raise Mistake("label must name a command instead of raw bytes")

                    self._name_waiting_labels(item)
            except Mistake as mistake:
                mistakes.append((number, str(mistake)))

                # Bind broken commands to a sentinel to avoid a second error at each label reference.
                if label is None:
                    self._name_waiting_labels(_BROKEN)

                continue

            if target is not None and isinstance(item, Jump | OpenTrack):
                self.references.append(_Reference(item, target, self.scope, number))

            items.append(item)
            item_lines.append(number)

    def finish(self) -> Sequence:
        for label in self.waiting:
            self.mistakes.append((label.line, f"no command follows label {label.name!r}"))

        for reference in self.references:
            try:
                reference.command.target = self._find(reference)
            except Mistake as mistake:
                self.mistakes.append((reference.line, str(mistake)))

        if self.mistakes:
            raise MmlError(sorted(self.mistakes))

        return Sequence(self.items, self._stored_labels(), self.dialect)

    def _declare(self, name: str, line: int, forced: bool, text: str) -> None:
        stored = forced or not name.startswith("_")
        index = _LABEL_INDEX.search(text) if stored else None
        number = None
        if index is not None:
            digits = index.group(1)
            if len(digits) > MAX_NUMBER_LENGTH:
                raise Mistake(f"label index for {name!r} exceeds the numeric length limit")

            number = int(digits)

        label = _Label(name, line, number)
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

    def _name_waiting_labels(self, command: Command) -> None:
        for label in self.waiting:
            label.command = command

        self.waiting.clear()

    def _find(self, reference: _Reference) -> Command:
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

        if label is None or label.command is None:
            raise Mistake(f"no label named {name!r}")

        return label.command

    def _stored_labels(self) -> dict[str, Command]:
        labels = list(self.stored.values())
        indices = [label.index for label in labels if label.index is not None]
        last = max(indices, default=-1)

        # Unindexed labels follow indexed labels in source order.
        def place(entry: tuple[int, _Label]) -> tuple[int, int]:
            position, label = entry
            index = label.index if label.index is not None else last + 1 + position
            return index, position

        ordered = sorted(enumerate(labels), key=place)
        return {label.name: label.command for _, label in ordered if label.command is not None}


def _not_code(character: str) -> str:
    return f"expected ASCII outside comments, got {character!r}"
