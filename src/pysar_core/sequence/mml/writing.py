"""Write SEQ MML while preserving labels and unknown bytecode.

to_mml() produces editable text. listing() also maps command indexes to source-line numbers. Generated labels identify
unnamed branch targets by byte offset. Commands without a safe textual form remain raw bytes.
"""

import re
from collections.abc import Callable
from typing import NamedTuple

from pysar_core.errors import WriteError
from pysar_core.sequence.bytecode import Sequence, command_offsets, encode_command
from pysar_core.sequence.commands import (
    MAX_KEY,
    AllocTrack,
    Argument,
    Command,
    Data,
    ExCommand,
    Jump,
    Note,
    Opcode,
    OpenTrack,
    Random,
    Simple,
    Variable,
    ends_flow,
)
from pysar_core.sequence.dialect import Dialect
from pysar_core.sequence.mml.names import (
    CONDITIONAL_SUFFIX,
    EX_NAMES,
    NAMES,
    SWITCHES,
    TIME_SUFFIXES,
    VALUE_SUFFIXES,
    note_name,
)
from pysar_core.sequence.tracks import MAX_VELOCITY

INDENT = " " * 4
_LABEL_NAME = re.compile(r"(?!#)[!-+\--9<-~]+")


class Listing(NamedTuple):
    text: str
    lines: list[int]


def to_mml(sequence: Sequence) -> str:
    return listing(sequence).text


def listing(sequence: Sequence) -> Listing:
    labels = _Labels(sequence)
    dialect = sequence.dialect
    unnamed = _Unnamed.of(dialect)
    lines: list[str] = []
    item_lines = []
    for item in sequence.commands:
        declarations = labels.declared_at(item)
        if declarations:
            if lines:
                lines.append("")

            lines += declarations

        lines.append(INDENT + _format_item(item, labels, dialect, unnamed))
        item_lines.append(len(lines))

    return Listing("".join(f"{line}\n" for line in lines), item_lines)


class _Unnamed(NamedTuple):
    opcodes: frozenset[int]
    ex_opcodes: frozenset[int]

    @classmethod
    def of(cls, dialect: Dialect) -> "_Unnamed":
        opcodes = range(MAX_KEY + 1, 0x100)
        ex_opcodes = range(0x100)
        stored = [opcode for opcode in opcodes if dialect.stores(opcode)]
        ex_stored = [opcode for opcode in ex_opcodes if dialect.stores_ex(opcode)]
        return cls(
            frozenset(opcode for opcode in stored if not dialect.knows(opcode)),
            frozenset(opcode for opcode in ex_stored if not dialect.knows_ex(opcode)),
        )


class _Labels:
    # Use byte offsets in generated labels to keep unnamed targets recognizable after text edits.
    def __init__(self, sequence: Sequence) -> None:
        self._declarations: dict[Command | Data, list[str]] = {}
        self._names: dict[Command | Data, str] = {}
        positions = sequence.positions()

        for index, (name, command) in enumerate(sequence.labels.items()):
            if command not in positions:
                raise WriteError(f"label {name!r} points outside the sequence")

            if not _LABEL_NAME.fullmatch(name):
                raise WriteError(f"label {name!r} cannot be represented in MML")

            written = f"::{name}" if name.startswith("_") else name
            declaration = f"{written}: ;; @labl-index {index}"
            self._declarations.setdefault(command, []).append(declaration)
            self._names.setdefault(command, written)

        starts = _piece_starts(sequence)
        offsets = command_offsets(sequence)
        taken = set(sequence.labels)
        for item, offset in zip(sequence.commands, offsets, strict=True):
            if item not in starts or item in self._names:
                continue

            name = f"_entry_{offset:06X}"
            while name in taken:
                name += "_"

            taken.add(name)
            self._declarations[item] = [f"{name}:"]
            self._names[item] = name

    def declared_at(self, item: Command | Data) -> list[str]:
        return self._declarations.get(item, [])

    def name_of(self, command: Command | None) -> str:
        if command is None or command not in self._names:
            raise WriteError("jump target is absent from the sequence")

        return self._names[command]


def _piece_starts(sequence: Sequence) -> set[Command]:
    starts: set[Command] = set()
    previous: Command | Data | None = None
    for item in sequence.commands:
        after_code = isinstance(previous, Command) and not ends_flow(previous)
        if isinstance(item, Command) and not after_code:
            starts.add(item)

        if isinstance(item, Jump | OpenTrack) and item.target is not None:
            starts.add(item.target)

        previous = item

    return starts


def _format_item(item: Command | Data, labels: _Labels, dialect: Dialect, unnamed: _Unnamed) -> str:
    if isinstance(item, Data):
        return f"raw 0x{item.data.hex().upper()}"

    if _is_raw(item, unnamed):
        return f"raw 0x{encode_command(item, dialect).hex().upper()}"

    parts = _parts_of(item, labels, unnamed)
    suffix = CONDITIONAL_SUFFIX if item.conditional else ""
    time = item.time if isinstance(item, Simple) else None
    if time is not None:
        suffix += TIME_SUFFIXES[type(time)]

    arguments = list(parts.fixed)
    value = parts.value
    if isinstance(value, Random | Variable):
        suffix += VALUE_SUFFIXES[type(value)]
        arguments += _texts_of(value)
    elif value is not None:
        arguments.append(parts.format_value(value))

    if time is not None:
        arguments += _texts_of(time)

    name = parts.name + suffix
    return f"{name} {', '.join(arguments)}" if arguments else name


def _is_raw(command: Command, unnamed: _Unnamed) -> bool:
    if isinstance(command, Note):
        return MAX_VELOCITY < command.velocity <= 0xFF

    if isinstance(command, ExCommand):
        opcode = command.opcode
        return opcode not in EX_NAMES or opcode in unnamed.ex_opcodes

    return False


class _Parts(NamedTuple):
    name: str
    fixed: list[str]
    value: Argument | None = None
    format_value: Callable[[int], str] = str


def _parts_of(command: Command, labels: _Labels, unnamed: _Unnamed) -> _Parts:
    if isinstance(command, Note):
        return _Parts(note_name(command.key), [str(command.velocity)], command.length)

    if isinstance(command, Jump):
        name = "call" if command.opcode == Opcode.CALL else "jump"
        return _Parts(name, [labels.name_of(command.target)])

    if isinstance(command, OpenTrack):
        target = labels.name_of(command.target)
        return _Parts("open_track", [str(command.track), target])

    if isinstance(command, AllocTrack):
        return _Parts("alloc_track", [f"{command.tracks:016b}"])

    if isinstance(command, ExCommand):
        fixed = [] if command.variable is None else [str(command.variable)]
        return _Parts(EX_NAMES[command.opcode], fixed, command.argument)

    if not isinstance(command, Simple):
        raise WriteError(f"unsupported command type {type(command).__name__!r}")

    switch = SWITCHES.get(command.opcode)
    is_plain = not command.conditional and command.time is None
    if switch is not None and is_plain and command.argument in (0, 1):
        return _Parts(switch[0] if command.argument else switch[1], [])

    opcode = command.opcode
    named = NAMES.get(opcode) if opcode not in unnamed.opcodes else None
    format_value = note_name if opcode == Opcode.PORTA else str
    return _Parts(named or f"0x{opcode:02X}", [], command.argument, format_value)


def _texts_of(argument: Argument) -> list[str]:
    if isinstance(argument, Random):
        return [str(argument.minimum), str(argument.maximum)]

    if isinstance(argument, Variable):
        return [str(argument.number)]

    return [str(argument)]
