from pysar_core.errors import FormatError, WriteError
from pysar_core.sequence.commands import Command
from pysar_core.sequence.jaiseq.commands import (
    GATE_VOICE,
    VOICE_MASK,
    VOICES,
    Extended,
    Instruction,
    Note,
    NoteOff,
    Operand,
    Printf,
    Register,
    Wait,
)
from pysar_core.sequence.jaiseq.dialect import (
    CommandInfo,
    JaiDialect,
    Layout,
    OperandType,
    Points,
)
from pysar_core.sequence.jaiseq.jaudio1.opcodes import (
    FAMILY_MASK,
    LOW_NIBBLE,
    NOTE_OFFS,
    PARAM,
    REG,
    RELEASED,
    TABLE,
    WAIT_8,
    WAIT_16,
    Opcode1,
    branch_operands,
    reg_op_operands,
    reg_table_operands,
)
from pysar_core.sequence.jaiseq.stored import (
    BYTE_ORDER,
    PREFIX_SIZE,
    CommandWriter,
    Found,
    covered_operands,
    read_instruction,
    scan_text,
    stored_types,
    usual_prefix,
)

LENGTH_SIZE_SHIFT = 3
LENGTH_SIZE_MASK = 0x03
FROM_REGISTER = 0x80
KEY_FROM_REGISTER = 0x80
VOICE_FROM_REGISTER = 0x18
TIE = 0x20
SWEEP = 0x40
WAIT_SIZES = {WAIT_8: 1, WAIT_16: 2}
_MAX_BYTE = 0xFF

_CUSTOM = (Opcode1.CALL_F, Opcode1.JMP_F, Opcode1.REG_OP, Opcode1.REG_TABLE)


def length_size(flags: int) -> int:
    return flags >> LENGTH_SIZE_SHIFT & LENGTH_SIZE_MASK


#
# Reading
#


def read_command(view: memoryview, start: int, dialect: JaiDialect) -> Found:
    try:
        return _read_command(view, start, dialect)
    except IndexError:
        raise FormatError("The sequence data ends in the middle of a command.", offset=start) from None


def _read_command(view: memoryview, start: int, dialect: JaiDialect) -> Found:
    byte = view[start]
    if byte in dialect.notes:
        return _read_note(view, start)

    family = byte & FAMILY_MASK
    if byte in WAIT_SIZES:
        size = WAIT_SIZES[byte]
        end = start + 1 + size
        if end > len(view):
            raise IndexError(end)

        ticks = int.from_bytes(view[start + 1 : end], BYTE_ORDER)
        stored = None if size == _wait_size(ticks) else size
        return Found(Wait(ticks, stored), end)

    if byte in NOTE_OFFS:
        voice = byte & VOICE_MASK
        if byte & RELEASED:
            return Found(NoteOff(voice, release=view[start + 1]), start + 2)

        return Found(NoteOff(voice), start + 1)

    if family in (PARAM, REG):
        if byte in _CUSTOM:
            return _read_custom(view, start + 1, byte, dialect, None)

        return read_instruction(view, start + 1, byte, dialect, None, 0)

    prefix = None
    covered = 0
    position = start + 1
    opcode = byte
    if byte in dialect.prefixes:
        opcode, mask = view[position], view[position + 1]
        prefix = bytes((byte, mask))
        covered = covered_operands(prefix)
        position += PREFIX_SIZE
        if opcode < TABLE:
            raise FormatError(
                "A register prefix has to come before a command of the table.",
                offset=start,
            )
    elif byte < TABLE:
        raise FormatError(
            f"0x{byte:02X} takes its opcode from a register "
            "whose value only the game knows.",
            offset=start,
        )

    info = dialect.info(opcode)
    if info.layout is Layout.TEXT:
        return _read_printf(view, position, dialect, prefix)

    if opcode in _CUSTOM:
        return _read_custom(view, position, opcode, dialect, prefix)

    return read_instruction(view, position, opcode, dialect, prefix, covered)


def _read_note(view: memoryview, start: int) -> Found:
    key, flags, velocity = view[start], view[start + 1], view[start + 2]
    position = start + 3
    if flags & VOICE_MASK != GATE_VOICE:
        return Found(Note(key, flags, velocity, None), position)

    gate = view[position]
    position += 1
    size = length_size(flags)
    end = position + size
    if end > len(view):
        raise IndexError(end)

    length = int.from_bytes(view[position:end], BYTE_ORDER)
    return Found(Note(key, flags, velocity, length, gate=gate), end)


def custom_operands(opcode: int, first: int, second: int = 0) -> tuple[OperandType, ...]:
    if opcode in (Opcode1.CALL_F, Opcode1.JMP_F):
        return OperandType.U8, *branch_operands(first)

    if opcode == Opcode1.REG_TABLE and is_reg_op(first):
        return OperandType.U8, *custom_operands(Opcode1.REG_OP, second)

    others = reg_op_operands(first)
    if opcode == Opcode1.REG_TABLE:
        others = reg_table_operands(first)

    return OperandType.U8, OperandType.U8, *others


def is_reg_op(selector: int) -> bool:
    return selector & LOW_NIBBLE == Opcode1.REG_OP & LOW_NIBBLE


def custom_points(opcode: int, first: int) -> dict[int, Points]:
    if opcode not in (Opcode1.CALL_F, Opcode1.JMP_F):
        return {}

    kinds = custom_operands(opcode, first)
    if kinds[1:] == (OperandType.U24,):
        return {1: Points.CODE}

    if kinds[2:] == (OperandType.U24,):
        return {2: Points.JUMP_TABLE}

    return {}


def _read_custom(
    view: memoryview,
    position: int,
    opcode: int,
    dialect: JaiDialect,
    prefix: bytes | None,
) -> Found:
    second = view[position + 1] if position + 1 < len(view) else 0
    kinds = custom_operands(opcode, view[position], second)
    points = custom_points(opcode, view[position])
    operands: list[Operand] = []
    addresses = []
    for index, kind in enumerate(kinds):
        end = position + kind.size
        if end > len(view):
            raise IndexError(end)

        value = int.from_bytes(view[position:end], BYTE_ORDER)
        position = end
        if kind is OperandType.REGISTER:
            operands.append(Register(value))
            continue

        if index in points:
            addresses.append((index, points[index], value))

        operands.append(value)

    command = Instruction(opcode, tuple(operands), prefix)
    return Found(command, position, tuple(addresses))


def _read_printf(view: memoryview, position: int, dialect: JaiDialect, prefix: bytes | None) -> Found:
    end, count, terminated = scan_text(view, position, dialect.printf_buffer)
    text = bytes(view[position:end])
    position = end + 1 if terminated else end
    values = tuple(view[position : position + count])
    if len(values) < count:
        raise IndexError(position)

    return Found(Printf(text, values, prefix), position + count)


def _wait_size(ticks: int) -> int:
    return 1 if ticks <= _MAX_BYTE else 2


#
# Writing
#


class CommandWriter1(CommandWriter):
    def write(self, command: Command) -> None:
        if command.conditional:
            raise WriteError(
                "JaiSeq has no if prefix: conditions are operands of "
                "call_f, jmp_f and ret_f."
            )

        if isinstance(command, Note):
            self._write_note1(command)
        elif isinstance(command, NoteOff):
            self._write_note_off1(command)
        elif isinstance(command, Wait):
            self._write_wait(command)
        elif isinstance(command, Instruction):
            self._write_instruction1(command)
        elif isinstance(command, Printf):
            self._write_printf1(command)
        elif isinstance(command, Extended):
            raise WriteError("JAudio1 has no extended commands.")
        else:
            raise WriteError(f"{type(command).__name__} isn't a JaiSeq command.")

    def _write_note1(self, note: Note) -> None:
        if note.key not in self.dialect.notes:
            raise WriteError(f"Key {note.key} is outside the notes.")

        _check_byte(note.flags, "The flags of a note")
        _check_byte(note.velocity, "The velocity of a note")
        if note.length_size is not None:
            raise WriteError("JAudio1's flags say how long a note's length is.")

        if note.voice != GATE_VOICE:
            if note.length is not None or note.gate is not None:
                raise WriteError("Only gate notes have a length and a gate.")

            self.writer.write(bytes((note.key, note.flags, note.velocity)))
            return

        if note.length is None or note.gate is None:
            raise WriteError("A note on voice 0 is a gate note: it needs a gate.")

        _check_byte(note.gate, "The gate of a note")
        size = length_size(note.flags)
        if not 0 <= note.length < 1 << 8 * size:
            raise WriteError(
                f"A length of {note.length} doesn't fit into {size} bytes, "
                "as the flags of the note say."
            )

        self.writer.write(bytes((note.key, note.flags, note.velocity, note.gate)))
        self.writer.write(note.length.to_bytes(size, BYTE_ORDER))

    def _write_note_off1(self, command: NoteOff) -> None:
        if not 0 < command.voice < VOICES:
            raise WriteError(f"Voice {command.voice} is outside the voices 1 to 7.")

        if command.alias:
            raise WriteError("JAudio1's note-offs have no aliases.")

        if command.release is None:
            self.writer.u8(WAIT_8 | command.voice)
            return

        _check_byte(command.release, "The release of a note-off")
        self.writer.write(bytes((WAIT_16 | command.voice, command.release)))

    def _write_wait(self, command: Wait) -> None:
        if command.prefix is not None:
            raise WriteError("JAudio1's waits have no register prefix.")

        size = command.ticks_size
        if size is None:
            size = _wait_size(command.ticks)

        if size not in WAIT_SIZES.values() or not 0 <= command.ticks < 1 << 8 * size:
            raise WriteError(
                f"A wait of {command.ticks} ticks can't be stored in {size} bytes: "
                "Use wait_3 for waits up to 16777215 ticks."
            )

        self.writer.u8(WAIT_8 if size == 1 else WAIT_16)
        self.writer.write(command.ticks.to_bytes(size, BYTE_ORDER))

    def _write_instruction1(self, command: Instruction) -> None:
        dialect = self.dialect
        opcode = command.opcode
        if not PARAM <= opcode <= _MAX_BYTE or opcode & FAMILY_MASK == Opcode1.PREFIX:
            raise WriteError(f"0x{opcode:02X} isn't an opcode of the {dialect.name}.")

        info = dialect.info(opcode)
        prefix = command.prefix
        if prefix is not None and opcode < TABLE:
            raise WriteError(f"{info.name} can't have a register prefix.")

        if info.layout is Layout.CUSTOM:
            self._write_custom(command, info)
            return

        if info.layout is not Layout.OPERANDS:
            raise WriteError(f"{info.name} needs its own kind of command.")

        operands = list(command.operands)
        if len(operands) != len(info.operands):
            count = len(info.operands)
            raise WriteError(
                f"{info.name} takes {count} operands, not {len(operands)}."
            )

        if prefix is None:
            prefix = usual_prefix(dialect, info, operands)

        self._write_prefixed(opcode, prefix)
        covered = 0 if prefix is None else covered_operands(prefix)
        for index, kind in enumerate(stored_types(info, covered)):
            self._write_operand(info, index, operands[index], kind)

    def _write_custom(self, command: Instruction, info: CommandInfo) -> None:
        operands = command.operands
        first = operands[0] if operands else None
        if not isinstance(first, int) or not 0 <= first <= _MAX_BYTE:
            raise WriteError(f"The first operand of {info.name} has to be a byte.")

        second = operands[1] if len(operands) > 1 else 0
        kinds = custom_operands(
            command.opcode, first, second if isinstance(second, int) else 0
        )
        if len(operands) != len(kinds):
            raise WriteError(
                f"{info.name} with 0x{first:02X} takes {len(kinds)} operands, "
                f"not {len(operands)}."
            )

        self._write_prefixed(command.opcode, command.prefix)
        points = custom_points(command.opcode, first)
        for index, (operand, kind) in enumerate(zip(operands, kinds, strict=True)):
            # How the operand is stored, as if the table said so
            pointing = points.get(index)
            address = None if pointing is None else index
            stored = CommandInfo(info.name, kinds, address, pointing)
            self._write_operand(stored, index, operand, kind)

    def _write_printf1(self, command: Printf) -> None:
        text = command.text
        try:
            scanned = scan_text(text + bytes(1), 0, self.dialect.printf_buffer)
        except IndexError:
            scanned = (-1, 0, False)

        end, count, terminated = scanned
        if end != len(text):
            raise WriteError("The text of printf has a zero byte or is too long.")

        if count != len(command.values):
            raise WriteError(
                f"The text of printf prints {count} values, not {len(command.values)}."
            )

        for value in command.values:
            _check_byte(value, "A value of printf")

        self._write_prefixed(Opcode1.PRINTF, command.prefix)
        self.writer.write(text + bytes(1) if terminated else text)
        self.writer.write(bytes(command.values))

    def _write_prefixed(self, opcode: int, prefix: bytes | None) -> None:
        if prefix is None:
            self.writer.u8(opcode)
            return

        if len(prefix) != PREFIX_SIZE or prefix[0] not in self.dialect.prefixes:
            raise WriteError(
                f"{prefix.hex(' ')!r} isn't a register prefix with its mask "
                f"for {self.dialect.name}."
            )

        self.writer.write(bytes((prefix[0], opcode, prefix[1])))


def _check_byte(value: int, what: str) -> None:
    if not 0 <= value <= _MAX_BYTE:
        raise WriteError(f"{what} is {value}, which doesn't fit a byte.")
