"""Read and write individual JaiSeq commands for JAudio2.

read_command() preserves operand encodings and register prefixes. CommandWriter emits bytes while collecting addresses
for the bytecode layer to patch. Shared operand and printf utilities also support the JAudio1 command codec.
"""

from collections.abc import Callable
from typing import Literal, NamedTuple

from pysar_core.binary import BinaryWriter, Buffer
from pysar_core.errors import FormatError, WriteError
from pysar_core.sequence.commands import Command, Data
from pysar_core.sequence.jaiseq.commands import (
    GATE_VOICE,
    NOTE_OFF_ALIAS,
    VOICE_MASK,
    VOICES,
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
from pysar_core.sequence.jaiseq.dialect import CommandInfo, JaiDialect, Layout, OperandType, Points

OFFSET_SIZE = 3
MAX_OFFSET = (1 << 8 * OFFSET_SIZE) - 1

VARIABLE_LENGTH_BITS = 7
VALUE_BITS = (1 << VARIABLE_LENGTH_BITS) - 1
MORE_BYTES = 0x80

PREFIX_SIZE = 2
PREFIX_COUNT_MASK = 0x07
FIRST_OPERAND_BIT = 0x80

TEXT_END = 0x00
TEXT_ESCAPE = ord("\\")
TEXT_VALUE = ord("%")

BYTE_ORDER: Literal["big"] = "big"
_MAX_BYTE = 0xFF


class Found(NamedTuple):
    command: Command
    end: int
    addresses: tuple[tuple[int, Points, int], ...] = ()


def read_command(view: memoryview, start: int, dialect: JaiDialect) -> Found:
    if dialect.reader is not None:
        return dialect.reader(view, start, dialect)

    try:
        return _read_command(view, start, dialect)
    except IndexError as error:
        raise FormatError("sequence data ends inside a command", offset=start) from error


def _read_command(view: memoryview, start: int, dialect: JaiDialect) -> Found:
    byte = view[start]
    if byte in dialect.notes:
        return _read_note(view, start, dialect)

    if byte in dialect.note_offs:
        command = NoteOff(byte & VOICE_MASK, alias=bool(byte & NOTE_OFF_ALIAS))
        return Found(command, start + 1)

    position = start + 1
    prefix = None
    covered = 0
    opcode = byte
    if byte in dialect.prefixes:
        mask, opcode = view[position], view[position + 1]
        prefix = bytes((byte, mask))
        covered = covered_operands(prefix)
        position += PREFIX_SIZE

    if opcode < dialect.first_opcode:
        if prefix is None:
            raise FormatError(f"opcode {byte:#04x} is unavailable in {dialect.name!r}", offset=start)

        raise FormatError("register prefix is not followed by a table opcode", offset=start)

    info = dialect.info(opcode)
    if info.layout is Layout.EXTENDED:
        extended = view[position]
        if extended >= dialect.extended_count:
            raise FormatError(f"extended opcode {extended:#04x} exceeds the command table", offset=start)

        return Found(Extended(extended, prefix), position + 1)

    if info.layout is Layout.VARIABLE_LENGTH:
        ticks, size, position = _read_variable_length(view, position, dialect)
        return Found(Wait(ticks, size, prefix), position)

    if info.layout is Layout.TEXT:
        return _read_printf(view, position, dialect, prefix)

    return read_instruction(view, position, opcode, dialect, prefix, covered)


def _read_note(view: memoryview, start: int, dialect: JaiDialect) -> Found:
    key, flags, velocity = view[start], view[start + 1], view[start + 2]
    position = start + 3
    if flags & VOICE_MASK != GATE_VOICE:
        return Found(Note(key, flags, velocity, None), position)

    length, size, position = _read_variable_length(view, position, dialect)
    return Found(Note(key, flags, velocity, length, size), position)


def read_instruction(
    view: memoryview, position: int, opcode: int, dialect: JaiDialect, prefix: bytes | None, covered: int
) -> Found:
    info = dialect.info(opcode)
    operands: list[Operand] = []
    addresses = []
    for index, kind in enumerate(stored_types(info, covered)):
        if kind is OperandType.REGISTER:
            operands.append(Register(view[position]))
            position += 1
            continue

        end = position + kind.size
        if end > len(view):
            raise IndexError(position)

        value = int.from_bytes(view[position:end], BYTE_ORDER)
        if index in info.addresses and info.points is not None:
            addresses.append((index, info.points, value))

        operands.append(value)
        position = end

    if prefix == usual_prefix(dialect, info, operands):
        prefix = None

    command = Instruction(opcode, tuple(operands), prefix)
    return Found(command, position, tuple(addresses))


def _read_variable_length(view: memoryview, position: int, dialect: JaiDialect) -> tuple[int, int | None, int]:
    start = position
    value = 0
    for size in range(1, dialect.variable_length_bytes + 1):
        byte = view[position]
        position += 1
        value = value << VARIABLE_LENGTH_BITS | byte & VALUE_BITS
        if not byte & MORE_BYTES:
            stored = None if size == _variable_length_size(value) else size
            return value, stored, position

    raise FormatError(f"variable-length integer exceeds {dialect.variable_length_bytes} bytes", offset=start)


def _read_printf(view: memoryview, position: int, dialect: JaiDialect, prefix: bytes | None) -> Found:
    end, count, terminated = scan_text(view, position, dialect.printf_buffer)
    text = bytes(view[position:end])
    position = end + 1 if terminated else end
    values = tuple(view[position : position + count])
    if len(values) < count:
        raise IndexError(position)

    return Found(Printf(text, values, prefix), position + count)


def scan_text(data: Buffer, start: int, limit: int) -> tuple[int, int, bool]:
    position = start
    index = 0
    values = 0
    while index < limit:
        byte = data[position]
        position += 1
        if byte == TEXT_END:
            return position - 1, values, True

        if byte in (TEXT_ESCAPE, TEXT_VALUE):
            following = data[position]
            position += 1
            if following == TEXT_END:
                return position - 1, values, True

            # Each printf conversion letter also occupies one byte in the engine buffer.
            if byte == TEXT_VALUE:
                values += 1
                index += 1

        index += 1

    return position, values, False


def covered_operands(prefix: bytes) -> int:
    count = (prefix[0] & PREFIX_COUNT_MASK) + 1
    mask = prefix[1]
    covered = (1 << index for index in range(count) if mask & FIRST_OPERAND_BIT >> index)
    return sum(covered)


def stored_types(info: CommandInfo, covered: int) -> list[OperandType]:
    return [OperandType.REGISTER if covered >> index & 1 else kind for index, kind in enumerate(info.operands)]


def usual_prefix(dialect: JaiDialect, info: CommandInfo, operands: list[Operand]) -> bytes | None:
    mask = 0
    for index, (operand, kind) in enumerate(zip(operands, info.operands, strict=True)):
        if isinstance(operand, Register) and kind is not OperandType.REGISTER:
            mask |= FIRST_OPERAND_BIT >> index

    if not mask:
        return None

    return bytes((dialect.prefixes.start | len(operands) - 1, mask))


def _variable_length_size(value: int) -> int:
    return max(1, -(-value.bit_length() // VARIABLE_LENGTH_BITS))


class CommandWriter:
    def __init__(self, writer: BinaryWriter, dialect: JaiDialect, write_offset: Callable[[Item], None]) -> None:
        self.writer = writer
        self.dialect = dialect
        self.write_offset = write_offset
        # Some command records have dedicated encodings outside the instruction table.
        items = list(dialect.commands.items())
        self._opcodes = {info.layout: opcode for opcode, info in reversed(items)}

    def write(self, command: Command) -> None:
        if command.conditional:
            raise WriteError("conditions belong in JaiSeq branch operands. The if prefix is unsupported")

        if isinstance(command, Note):
            self._write_note(command)
        elif isinstance(command, NoteOff):
            self._write_note_off(command)
        elif isinstance(command, Instruction):
            self._write_instruction(command)
        elif isinstance(command, Wait):
            self._write_opcode(Layout.VARIABLE_LENGTH, command.prefix)
            self._write_variable_length(command.ticks, command.ticks_size)
        elif isinstance(command, Printf):
            self._write_printf(command)
        elif isinstance(command, Extended):
            self._write_extended(command)
        else:
            raise WriteError(f"unsupported JaiSeq command type {type(command).__name__!r}")

    def _write_note(self, note: Note) -> None:
        if note.key not in self.dialect.notes:
            raise WriteError(f"note key must be 0..127, got {note.key!r}")

        _check_byte(note.flags, "note flags")
        _check_byte(note.velocity, "note velocity")
        if note.gate is not None:
            raise WriteError("gate operands are only stored by JAudio1 notes")

        gate = note.voice == GATE_VOICE
        if gate and note.length is None:
            raise WriteError("voice 0 requires a note length")

        if not gate and note.length is not None:
            raise WriteError("only voice 0 accepts a note length")

        self.writer.write(bytes((note.key, note.flags, note.velocity)))
        if note.length is not None:
            self._write_variable_length(note.length, note.length_size)

    def _write_note_off(self, command: NoteOff) -> None:
        if not 0 <= command.voice < VOICES:
            raise WriteError(f"note-off voice must be 0..7, got {command.voice!r}")

        if command.release is not None:
            raise WriteError("note-off release operands are only stored by JAudio1")

        alias = NOTE_OFF_ALIAS if command.alias else 0
        self.writer.u8(self.dialect.note_offs.start | alias | command.voice)

    def _write_instruction(self, command: Instruction) -> None:
        dialect = self.dialect
        opcode = command.opcode
        if not dialect.first_opcode <= opcode <= _MAX_BYTE:
            raise WriteError(f"opcode {opcode:#04x} is unavailable in {dialect.name!r}")

        info = dialect.info(opcode)
        if info.layout is not Layout.OPERANDS:
            raise WriteError(f"command {info.name!r} requires its dedicated command class")

        operands = list(command.operands)
        if len(operands) != len(info.operands):
            count = len(info.operands)
            raise WriteError(f"command {info.name!r} operand count must be {count}, got {len(operands)}")

        prefix = command.prefix
        if prefix is None:
            prefix = usual_prefix(dialect, info, operands)

        self._write_prefix(prefix)
        covered = 0 if prefix is None else covered_operands(prefix)
        self.writer.u8(opcode)
        for index, kind in enumerate(stored_types(info, covered)):
            self._write_operand(info, index, operands[index], kind)

    def _write_operand(self, info: CommandInfo, index: int, operand: Operand, kind: OperandType) -> None:
        where = f"operand {index} of {info.name!r}"
        if kind is OperandType.REGISTER:
            if not isinstance(operand, Register):
                raise WriteError(f"{where} requires a register, got {operand!r}")

            _check_byte(operand.number, "register number")
            self.writer.u8(operand.number)
        elif isinstance(operand, Register):
            raise WriteError(f"{where} uses a register outside the prefix mask")
        elif index in info.addresses:
            # Interrupt vector addresses may refer to raw data when table discovery is incomplete.
            points = info.points if info.jumps else None
            if isinstance(operand, int) or not _points_at(points, operand):
                raise WriteError(f"{where} requires a reference to {_WHAT[points]}")

            self.write_offset(operand)
        elif isinstance(operand, int):
            if not 0 <= operand < 1 << 8 * kind.size:
                raise WriteError(f"{where} must fit {kind.name}, got {operand!r}")

            self.writer.write(operand.to_bytes(kind.size, BYTE_ORDER))
        else:
            raise WriteError(f"{where} requires a number, got {operand!r}")

    def _write_printf(self, command: Printf) -> None:
        text = command.text
        try:
            scanned = scan_text(text + bytes(1), 0, self.dialect.printf_buffer)
        except IndexError:
            scanned = (-1, 0, False)

        end, count, terminated = scanned
        if end != len(text):
            raise WriteError(f"printf text contains a zero byte or exceeds its buffer: {command.text!r}")

        if count != len(command.values):
            raise WriteError(f"printf operand count must be {count}, got {len(command.values)}")

        for value in command.values:
            _check_byte(value, "printf operand")

        self._write_opcode(Layout.TEXT, command.prefix)
        self.writer.write(text + bytes(1) if terminated else text)
        self.writer.write(bytes(command.values))

    def _write_extended(self, command: Extended) -> None:
        if not 0 <= command.opcode < self.dialect.extended_count:
            raise WriteError(f"extended opcode {command.opcode:#04x} is unavailable in {self.dialect.name!r}")

        self._write_opcode(Layout.EXTENDED, command.prefix)
        self.writer.u8(command.opcode)

    def _write_opcode(self, layout: Layout, prefix: bytes | None) -> None:
        opcode = self._opcodes.get(layout)
        if opcode is None:
            raise WriteError(f"command layout {layout.name!r} is unavailable in {self.dialect.name!r}")

        self._write_prefix(prefix)
        self.writer.u8(opcode)

    def _write_prefix(self, prefix: bytes | None) -> None:
        if prefix is None:
            return

        if len(prefix) != PREFIX_SIZE or prefix[0] not in self.dialect.prefixes:
            raise WriteError(f"register prefix {prefix.hex(' ')!r} has an unsupported mask for {self.dialect.name!r}")

        self.writer.write(prefix)

    def _write_variable_length(self, value: int, size: int | None) -> None:
        most = self.dialect.variable_length_bytes
        if not 0 <= value < 1 << VARIABLE_LENGTH_BITS * most:
            raise WriteError(f"variable-length integer does not fit {most} bytes, got {value!r}")

        needed = _variable_length_size(value)
        size = needed if size is None else size
        if not needed <= size <= most:
            raise WriteError(f"value {value!r} does not fit {size} bytes")

        # Variable-length integers store high groups first. The high bit marks a following group.
        shifts = reversed(range(size))
        groups = [value >> VARIABLE_LENGTH_BITS * shift & VALUE_BITS for shift in shifts]
        marked = [group | MORE_BYTES for group in groups[:-1]]
        self.writer.write(bytes([*marked, groups[-1]]))


_WHAT = {Points.CODE: "a command", Points.JUMP_TABLE: "a JumpTable", Points.DATA: "an item", None: "an item"}


def _points_at(points: Points | None, item: Item) -> bool:
    if points is Points.CODE:
        return isinstance(item, Command)

    if points is Points.JUMP_TABLE:
        return isinstance(item, JumpTable)

    return isinstance(item, Command | Data | JumpTable)


def _check_byte(value: int, what: str) -> None:
    if not 0 <= value <= _MAX_BYTE:
        raise WriteError(f"{what} must fit an unsigned byte, got {value!r}")
