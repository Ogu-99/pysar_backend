"""Build diagnostic listings of JaiSeq bytecode.

listing() shows commands with their stored offsets and generated names. reached_listing() limits the display to code
reachable from one entry point. Editable round-trip text belongs to jaiseq.mml instead.
"""

from collections.abc import Mapping

from pysar_core.sequence.commands import Command, Data
from pysar_core.sequence.jaiseq.bytecode import Sequence, command_offsets, ends_flow, layout, references_of
from pysar_core.sequence.jaiseq.commands import (
    GATE_VOICE,
    VOICE_MASK,
    Extended,
    Instruction,
    Item,
    JumpTable,
    Note,
    NoteOff,
    Operand,
    Printf,
    Register,
    Wait,
)
from pysar_core.sequence.jaiseq.dialect import JaiDialect, Layout, OperandType
from pysar_core.sequence.jaiseq.jaudio1.listing import describe1

# Raw data uses fixed-width rows to align byte offsets across the listing.
DATA_PER_LINE = 16
BYTES_COLUMN = 30

_INDENT = "    "


def label_names(sequence: Sequence, offsets: list[int] | None = None) -> dict[Item, list[str]]:
    names: dict[Item, list[str]] = {}
    for name, command in sequence.labels.items():
        names.setdefault(command, []).append(name)

    if offsets is None:
        offsets = command_offsets(sequence)

    starts = dict(zip(sequence.commands, offsets, strict=True))
    for item in sequence.commands:
        for target in references_of(item):
            if target not in names and target in starts:
                names[target] = [f"{_letter(target)}_{starts[target]:06X}"]

    return names


def listing(sequence: Sequence, *, show_bytes: bool = False) -> str:
    return numbered_listing(sequence, show_bytes=show_bytes)[0]


def numbered_listing(sequence: Sequence, *, show_bytes: bool = False) -> tuple[str, list[int]]:
    return Listing(sequence, show_bytes=show_bytes).numbered()


def reached_listing(sequence: Sequence, start: str | Command, *, show_bytes: bool = False) -> str:
    return Listing(sequence, show_bytes=show_bytes).reached(start)


class Listing:
    def __init__(self, sequence: Sequence, *, show_bytes: bool = False) -> None:
        self.sequence = sequence
        self.show_bytes = show_bytes
        data, _, offsets = layout(sequence)

        self._data = data if show_bytes else b""
        self._offsets = offsets
        self._ends = [*offsets[1:], len(data)]
        self._names = label_names(sequence, offsets)

    def reached(self, start: str | Command) -> str:
        return self._listed(reached(self.sequence, start))[0]

    def name_of(self, item: Item) -> str | None:
        names = self._names.get(item)
        return names[0] if names else None

    def numbered(self) -> tuple[str, list[int]]:
        return self._listed(None)

    def _listed(self, only: set[Item] | None) -> tuple[str, list[int]]:
        sequence, names, data = self.sequence, self._names, self._data
        lines: list[str] = []
        numbers: list[int] = []
        items = zip(sequence.commands, self._offsets, self._ends, strict=True)
        for item, offset, end in items:
            if only is not None and item not in only:
                if lines and lines[-1]:
                    lines.append("")

                numbers.append(len(lines) + 1)
                continue

            lines.extend(f"{offset:06X} {name}:" for name in names.get(item, ()))
            numbers.append(len(lines) + 1)
            if isinstance(item, Data):
                lines.extend(_data_lines(item, offset))
                continue

            text = _describe(item, names, sequence.dialect)
            if self.show_bytes:
                stored = data[offset:end].hex(" ").upper()
                text = f"{stored:<{BYTES_COLUMN}} {text}"

            lines.append(f"{offset:06X} {_INDENT}{text}")

        while lines and not lines[-1]:
            lines.pop()

        return "\n".join(lines) + "\n", numbers


def reached(sequence: Sequence, start: str | Command, positions: Mapping[Item, int] | None = None) -> set[Item]:
    first = sequence.labels[start] if isinstance(start, str) else start
    commands = sequence.commands
    if positions is None:
        positions = sequence.positions()
    found: set[Item] = set()
    waiting: list[Item] = [first]
    while waiting:
        item = waiting.pop()
        if item in found:
            continue

        if not isinstance(item, Command):
            found.add(item)
            waiting += references_of(item)
            continue

        index = positions.get(item)
        while index is not None and index < len(commands):
            command = commands[index]
            if not isinstance(command, Command) or command in found:
                break

            found.add(command)
            waiting += references_of(command)
            if ends_flow(command, sequence.dialect):
                break

            index += 1

    return found


def _letter(item: Item) -> str:
    if isinstance(item, JumpTable):
        return "T"

    return "D" if isinstance(item, Data) else "L"


def _data_lines(data: Data, offset: int) -> list[str]:
    lines = []
    for start in range(0, len(data.data), DATA_PER_LINE):
        row = data.data[start : start + DATA_PER_LINE].hex(" ").upper()
        lines.append(f"{offset + start:06X} {_INDENT}data {row}")

    return lines


def _describe(item: Item, names: dict[Item, list[str]], dialect: JaiDialect) -> str:
    if dialect.generation == 1:
        text = describe1(item)
        if text is not None:
            return text

    if isinstance(item, JumpTable):
        targets = ", ".join(_name(target, names) for target in item.targets)
        return f"table {targets}".rstrip()

    if isinstance(item, Note):
        return _describe_note(item)

    if isinstance(item, NoteOff):
        alias = "  ; stored from 0x88 on" if item.alias else ""
        return f"voice_off {item.voice}{alias}"

    if isinstance(item, Instruction):
        return _describe_instruction(item, names, dialect)

    if isinstance(item, Wait):
        size = [] if item.ticks_size is None else [f"{item.ticks_size} bytes"]
        return _with_notes(f"wait {item.ticks}", _prefix_notes(item.prefix) + size)

    if isinstance(item, Printf):
        values = "".join(f", {value}" for value in item.values)
        text = f"printf {repr(item.text)[1:]}{values}"
        return _with_notes(text, _prefix_notes(item.prefix))

    if isinstance(item, Extended):
        name = dialect.extended.get(item.opcode, f"extended 0x{item.opcode:02X}")
        return _with_notes(name, _prefix_notes(item.prefix))

    return f"; {type(item).__name__}"


def _describe_note(note: Note) -> str:
    notes = []
    other_flags = note.flags & ~VOICE_MASK
    if other_flags:
        notes.append(f"flags 0x{other_flags:02X}")

    if note.voice == GATE_VOICE:
        if note.length_size is not None:
            notes.append(f"{note.length_size} bytes")

        text = f"gate_note {note.key}, {note.velocity}, {note.length}"
    else:
        text = f"voice_note {note.voice}, {note.key}, {note.velocity}"

    return _with_notes(text, notes)


def _describe_instruction(command: Instruction, names: dict[Item, list[str]], dialect: JaiDialect) -> str:
    info = dialect.info(command.opcode)
    kinds = list(info.operands) + [OperandType.U8] * len(command.operands)
    texts = [_operand(operand, kind, names) for operand, kind in zip(command.operands, kinds, strict=False)]

    first = command.operands[0] if command.operands else None
    if info.layout is Layout.CUSTOM and isinstance(first, int):
        texts[0] = f"0x{first:02X}"

    operands = ", ".join(texts)
    text = f"{info.name} {operands}".rstrip()
    return _with_notes(text, _prefix_notes(command.prefix))


def _operand(operand: Operand, kind: OperandType, names: dict[Item, list[str]]) -> str:
    if isinstance(operand, Register):
        return f"r{operand.number}"

    if not isinstance(operand, int):
        return _name(operand, names)

    if kind is OperandType.U16:
        return f"0x{operand:04X}"

    if kind is OperandType.U24:
        return f"0x{operand:06X}"

    return str(operand)


def _name(item: Item, names: dict[Item, list[str]]) -> str:
    found = names.get(item)
    return found[0] if found else "?"


def _prefix_notes(prefix: bytes | None) -> list[str]:
    return [] if prefix is None else [f"prefix {prefix.hex(' ').upper()}"]


def _with_notes(text: str, notes: list[str]) -> str:
    return f"{text}  ; {', '.join(notes)}" if notes else text
