"""Format JaiSeq items as editable MML lines.

ItemWriter uses a dialect's opcode table and a label resolver to format commands. Explicit options preserve unusual
stored forms. String escaping keeps printf payloads byte-for-byte representable.
"""

from collections.abc import Callable

from pysar_core.sequence.commands import Command, Data
from pysar_core.sequence.jaiseq.bytecode import encode_command
from pysar_core.sequence.jaiseq.commands import (
    GATE_VOICE,
    SWEEP,
    TIE,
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
from pysar_core.sequence.jaiseq.jaudio1 import stored as stored1
from pysar_core.sequence.jaiseq.mml.names import Shown, Words, shown_of
from pysar_core.sequence.mml import note_name

DATA_PER_LINE = 16
TARGETS_PER_LINE = 8

DEFAULT_GATE = 100
FROM_REGISTER = stored1.FROM_REGISTER
_GATE_FLAGS_2 = SWEEP | TIE
_KEY_FROM_REGISTER = stored1.KEY_FROM_REGISTER
_VOICE_FROM_REGISTER = stored1.VOICE_FROM_REGISTER
_SIGN16 = 0x8000
_WIDTHS = {OperandType.U8: 2, OperandType.U16: 4, OperandType.U24: 6}


_words: dict[int, tuple[JaiDialect, Words]] = {}


def words_of(dialect: JaiDialect) -> Words:
    found = _words.get(id(dialect))
    if found is None or found[0] is not dialect:
        found = _words[id(dialect)] = (dialect, Words(dialect))

    return found[1]


def hex_bytes(data: bytes) -> str:
    return data.hex(" ").upper()


def register(number: int) -> str:
    return f"r{number}"


def length_size_1(length: int) -> int:
    if length == 0:
        return 0

    if length < FROM_REGISTER:
        return 1

    return 2 if length <= 0xFFFF else 3


class ItemWriter:
    def __init__(self, dialect: JaiDialect, name_of: Callable[[Item], str]) -> None:
        self.dialect = dialect
        self.name_of = name_of
        self.words = words_of(dialect)
        self.first_generation = dialect.generation == 1

    def lines(self, item: Item) -> list[str]:
        if isinstance(item, Data):
            data = item.data
            rows = range(0, len(data), DATA_PER_LINE)
            return [f"data {hex_bytes(data[at : at + DATA_PER_LINE])}" for at in rows]

        if isinstance(item, JumpTable):
            names = [self.name_of(target) for target in item.targets]
            if not names:
                return ["table"]

            rows = range(0, len(names), TARGETS_PER_LINE)
            return [f"table {', '.join(names[at : at + TARGETS_PER_LINE])}" for at in rows]

        return [self.command(item)]

    def command(self, command: Command) -> str:
        if isinstance(command, Note):
            text = self._note_1(command) if self.first_generation else self._note_2(command)
        elif isinstance(command, NoteOff):
            text = self._note_off(command)
        elif isinstance(command, Wait):
            text = self._wait(command)
        elif isinstance(command, Printf):
            text = self._printf(command)
        elif isinstance(command, Extended):
            name = self.dialect.extended.get(command.opcode)
            text = name or f"extended 0x{command.opcode:02X}"
            text = _with(text, _prefix(command.prefix))
        elif isinstance(command, Instruction):
            text = self._instruction(command)
        else:
            text = None

        return text if text is not None else self._raw(command)

    def _raw(self, command: Command) -> str:
        return f"raw {hex_bytes(encode_command(command, self.dialect))}"

    def _note_2(self, note: Note) -> str | None:
        key = note_name(note.key)
        if note.voice != GATE_VOICE:
            if note.flags & ~VOICE_MASK or note.length is not None:
                return None

            return f"{key} {note.velocity}, voice {note.voice}"

        if note.flags & ~_GATE_FLAGS_2 or note.length is None:
            return None

        options = [option for bit, option in _FLAGS_2 if note.flags & bit]
        if note.length_size is not None:
            options.append(f"bytes {note.length_size}")

        return _with(f"{key} {note.velocity}, {note.length}", options)

    def _note_1(self, note: Note) -> str | None:
        flags = note.flags
        key = register(note.key) if flags & _KEY_FROM_REGISTER else note_name(note.key)
        velocity = _maybe_register(note.velocity)
        if note.voice != GATE_VOICE:
            voice = str(note.voice)
            source = flags & _VOICE_FROM_REGISTER
            if source == _VOICE_FROM_REGISTER:
                voice = register(note.voice - 1)
            elif source or flags & (stored1.TIE | stored1.SWEEP):
                return None

            return f"{key} {velocity}, voice {voice}"

        if note.length is None or note.gate is None:
            return None

        size = stored1.length_size(flags)
        if size == 1 and note.length >= FROM_REGISTER:
            length = register(note.length - FROM_REGISTER)
        else:
            length = str(note.length)

        options = []
        if note.gate != DEFAULT_GATE:
            options.append(f"gate {_maybe_register(note.gate)}")

        options += [option for bit, option in _FLAGS_1 if flags & bit]
        if size != length_size_1(note.length) and not length.startswith("r"):
            options.append(f"bytes {size}")

        return _with(f"{key} {velocity}, {length}", options)

    def _note_off(self, command: NoteOff) -> str | None:
        if command.alias:
            return None

        text = f"voice_off {command.voice}"
        if command.release is not None:
            text += f", release {command.release}"

        return text

    def _wait(self, command: Wait) -> str:
        options = [] if command.ticks_size is None else [f"bytes {command.ticks_size}"]
        return _with(f"wait {command.ticks}", options + _prefix(command.prefix))

    def _printf(self, command: Printf) -> str:
        values = [str(value) for value in command.values]
        texts = [f'"{escaped(command.text)}"', *values]
        return _with(f"printf {', '.join(texts)}", _prefix(command.prefix))

    def _instruction(self, command: Instruction) -> str:
        info = self.dialect.info(command.opcode)
        operands = command.operands
        kinds = list(info.operands)
        if info.layout is Layout.CUSTOM:
            first = operands[0] if operands else 0
            second = operands[1] if len(operands) > 1 else 0
            kinds = list(
                stored1.custom_operands(
                    command.opcode, first if isinstance(first, int) else 0, second if isinstance(second, int) else 0
                )
            )

        shown = shown_of(self.dialect, info.name)
        texts = [
            self._operand(
                operand,
                kinds[index] if index < len(kinds) else OperandType.U8,
                shown[index] if index < len(shown) else Shown.DECIMAL,
            )
            for index, operand in enumerate(operands)
        ]
        name = f"{info.name} {', '.join(texts)}" if texts else info.name
        return _with(name, _prefix(command.prefix))

    def _operand(self, operand: Operand, kind: OperandType, shown: Shown) -> str:
        if isinstance(operand, Register):
            return register(operand.number)

        if not isinstance(operand, int):
            return self.name_of(operand)

        return self.number(operand, kind, shown)

    def number(self, value: int, kind: OperandType, shown: Shown) -> str:
        if shown is Shown.HEX:
            return f"0x{value:0{_WIDTHS.get(kind, 2)}X}"

        if shown is Shown.SIGNED and kind is OperandType.U16:
            return str(value - 0x10000 if value >= _SIGN16 else value)

        if shown is Shown.KEY:
            return note_name(value) if 0 <= value < FROM_REGISTER else str(value)

        if shown is Shown.BRANCH:
            name = self.words.name_of(Shown.CONDITION, value)
            return name if name is not None else f"0x{value:02X}"

        name = self.words.name_of(shown, value)
        return name if name is not None else str(value)


_FLAGS_2 = ((SWEEP, "sweep"), (TIE, "tie"))
_FLAGS_1 = ((stored1.SWEEP, "sweep"), (stored1.TIE, "tie"))


def escaped(text: bytes) -> str:
    out = []
    for byte in text:
        character = chr(byte)
        if character in '"\\':
            out.append("\\" + character)
        elif 0x20 <= byte < 0x7F:
            out.append(character)
        else:
            out.append(f"\\x{byte:02X}")

    return "".join(out)


def _maybe_register(value: int) -> str:
    return register(value - FROM_REGISTER) if value >= FROM_REGISTER else str(value)


def _prefix(prefix: bytes | None) -> list[str]:
    return [] if prefix is None else [f"prefix 0x{prefix.hex().upper()}"]


def _with(text: str, options: list[str]) -> str:
    if not options:
        return text

    separator = ", " if " " in text else " "
    return f"{text}{separator}{', '.join(options)}"
