"""Find the keys JAudio1 code plays with each bank and program, without playing it.

key_usage() reads a sequence of its own, like music. engine_key_usage() reads an SE engine once for all of its sound
effects. Both follow the code with the Walk of jaiseq/key_usage.py and count notes by IBNK ID and program.

JAudio1 keeps the bank and program in register 6. Child tracks copy registers 6 to 13 from their parent unless they're
opened with their own. A track's notes add its transposition and its ancestors'. Register values follow the native
player's semantics, as far as the walk knows them.

An SE engine's category tracks call the sound effects through jump tables with the index the game writes to a port.
The walk starts at the engine's start like the game does, so each sound effect sees what its category track set up.
Notes count for the table entry that called them, and the engine's own notes for None.
"""

import threading
import weakref
from collections.abc import Callable, Iterable

from pysar_core.sequence.commands import Command
from pysar_core.sequence.jaiseq.bytecode import Sequence
from pysar_core.sequence.jaiseq.commands import MAX_KEY, Instruction, Item, Note, Register
from pysar_core.sequence.jaiseq.flow import MAX_TRACK_DEPTH, Code
from pysar_core.sequence.jaiseq.jaudio1.opcodes import (
    BASE_REGISTER,
    FAMILY_MASK,
    INDEXED,
    LOW_NIBBLE,
    NO_SOURCE,
    PARAM,
    REG,
    SOURCE_BITS,
    SUBTRACT,
    TABLE_FLAG,
    Opcode1,
    RegOperation,
)
from pysar_core.sequence.jaiseq.jaudio1.se import START, SeEngine
from pysar_core.sequence.jaiseq.jaudio1.stored import FROM_REGISTER, KEY_FROM_REGISTER, SWEEP, TIE
from pysar_core.sequence.jaiseq.jaudio1.tracks import (
    BANK_PROGRAM,
    BYTE_REGISTERS,
    DEFAULT_BANK_PROGRAM,
    DEFAULT_BEND_SENSE,
    DEFAULT_PAN_ARGUMENTS,
    DEFAULT_PRIORITY,
    FLAG,
    PAN_ARGUMENTS,
    PORT_BASE,
    PRIORITY,
    REGISTERS,
    WIDE_COUNT,
    WIDE_FIRST,
    Register1,
)
from pysar_core.sequence.jaiseq.key_usage import (
    NO_TRANSPOSITION,
    Frame,
    Later,
    Values,
    Walk,
    code_of,
    masked,
    s8,
    set_value,
    settled_walk,
    shifted,
    transpositions,
)
from pysar_core.sequence.jaiseq.registers import U8, U16, U32
from pysar_core.sequence.key_usage import MAX_CANDIDATES, MAX_VISITS, KeyUsage

JAUDIO1 = 1
MAX_VELOCITY = 0x7F
# The registers a child copies from its parent unless it's opened with its own
INHERITED = range(BANK_PROGRAM, PRIORITY + 1)
CHILD_FROM_REGISTER = 0x20
OWN_REGISTERS_FLAG = 0x80
# Visits per command of an SE engine. Its walk reaches every sound effect once per state of their category track.
ENGINE_VISITS = 40

# Values: register 6, the transposition, the ancestors' transpositions, the last note, its tie and the depth. The
# kept registers follow. The ancestors' transpositions are a mask with a bit per value modulo 256.
_PICK, _TRANSPOSE, _ABOVE, _LAST, _TIED, _DEPTH = range(6)
_START = (DEFAULT_BANK_PROGRAM, 0, NO_TRANSPOSITION, 0, 0, 0)
_DEFAULTS = {
    BANK_PROGRAM + 1: DEFAULT_BEND_SENSE,
    **{PAN_ARGUMENTS + index: value for index, value in enumerate(DEFAULT_PAN_ARGUMENTS)},
    PRIORITY: DEFAULT_PRIORITY,
}

# A9 operations by their high nibble. The others load.
_SHIFT, _SHIFT_SIGNED, _AND, _OR, _XOR, _NEGATE, _RANDOM = 0x10, 0x20, 0x30, 0x40, 0x50, 0x60, 0x90
_LOGIC: dict[int, Callable[[int, int], int]] = {
    _AND: lambda old, value: old & value,
    _OR: lambda old, value: old | value,
    _XOR: lambda old, value: old ^ value,
}
# Source kinds of the register operations
_FROM_REGISTER, _BYTE, _HIGH_BYTE, _WORD = 0x00, 0x04, 0x08, 0x0C
_NO_VALUE = -1
_UNKNOWN_BRANCHES = (Opcode1.CALL_F, Opcode1.JMP_F)

# The usage by entry command index or None, and whether the walk gave up
_Usages = tuple[dict[int | None, KeyUsage], bool]
# By engine: the usage of each entry, the usage of the engine's own notes and whether the walk gave up
_Engine = tuple[dict[Item, KeyUsage], KeyUsage | None, bool]
_engines: "weakref.WeakKeyDictionary[SeEngine, _Engine]" = weakref.WeakKeyDictionary()
_engines_lock = threading.Lock()


def key_usage(sequence: Sequence, start: Command, positions: dict[Item, int] | None = None) -> KeyUsage:
    """Find the keys the tracks starting at start play, by IBNK ID and program.

    Each note command counts once per bank, program and key it plays, however often the code reaches it.
    """
    _check(sequence)
    if positions is None:
        positions = sequence.positions()

    usages, partial = _walked(sequence, positions, positions[start], frozenset())
    return usages.get(None, KeyUsage(partial=partial))


def engine_key_usage(engine: SeEngine, entry: Command | None, pause: Callable[[], None] | None = None) -> KeyUsage:
    """Find the keys a sound effect of an SE engine plays, by IBNK ID and program.

    The engine is read once and kept while it's alive.

    Args:
        entry: The sound effect's entry. None asks for the notes the engine plays outside its sound effects.
        pause: Called now and then while the engine is read. It can wait for more urgent work.
    """
    sequence = engine.sequence
    _check(sequence)
    with _engines_lock:
        walked = _engines.get(engine)
        if walked is None:
            positions = sequence.positions()
            tables = frozenset(id(table) for table in engine.tables if table is not None)
            usages, partial = _walked(sequence, positions, positions[sequence.labels[START]], tables, pause)
            walked = _engines[engine] = (
                {sequence.commands[place]: usage for place, usage in usages.items() if place is not None},
                usages.get(None),
                partial,
            )

    entries, own, partial = walked
    found = own if entry is None else entries.get(entry)
    return KeyUsage(partial=partial) if found is None else found


def _check(sequence: Sequence) -> None:
    if sequence.dialect.generation != JAUDIO1:
        raise ValueError(f"expected a JAudio1 sequence, got generation {sequence.dialect.generation!r}")


def _walked(
    sequence: Sequence,
    positions: dict[Item, int],
    first: int,
    tables: frozenset[int],
    pause: Callable[[], None] | None = None,
) -> _Usages:
    code = code_of(sequence, positions)
    visits = max(MAX_VISITS, ENGINE_VISITS * len(sequence.commands)) if tables else MAX_VISITS

    def run(walk: Walk) -> None:
        walk.run(first, (), visits)

    if tables:
        # An engine's sound effects reach nearly all of its code. A walk to find what they reach saves nothing.
        registers = _read_registers(sequence.commands)
        walk = settled_walk(lambda later, _: _Walk1(code, registers, tables, later, pause), run)
        return walk.counted(), walk.partial

    walk = settled_walk(lambda later, _: _Walk1(code, (), tables, later), run)
    usages = walk.counted()
    if all(usage.complete for usage in usages.values()):
        return usages, walk.partial

    # Only code that reads registers needs them kept. Keeping all of them would multiply the states.
    registers = _read_registers(sequence.commands[index] for index in sorted({place[0] for place in walk.seen}))
    if not registers:
        return usages, walk.partial

    walk = settled_walk(lambda later, _: _Walk1(code, registers, tables, later), run)
    return walk.counted(), walk.partial


class _Walk1(Walk):
    def __init__(
        self,
        code: Code,
        registers: tuple[int, ...],
        tables: frozenset[int],
        later: Later,
        pause: Callable[[], None] | None = None,
    ) -> None:
        self.registers = {number: len(_START) + slot for slot, number in enumerate(registers)}
        start = (*_START, *(_DEFAULTS.get(number, 0) for number in registers))
        super().__init__(code, start, len(_START), tables, later, pause=pause)
        commands = code.commands
        self.ties = any(isinstance(item, Note) and item.flags & TIE for item in commands)
        self.sweeps = any(isinstance(item, Note) and item.flags & SWEEP for item in commands)

    def ran(self, index: int, values: Values) -> list[Values]:
        command = self.command(index)
        if isinstance(command, Note):
            return self._note(index, command, values)

        if not isinstance(command, Instruction):
            return [values]

        opcode = command.opcode
        family = opcode & FAMILY_MASK
        if family == PARAM:
            return [values]

        if family == REG:
            return self._register_operation(command, values)

        operands = command.operands
        if opcode == Opcode1.TRANSPOSE:
            value = self._operand(operands, 0, values)
            return [set_value(values, _TRANSPOSE, None if value is None else s8(value))]

        if opcode == Opcode1.SET_LAST_NOTE:
            if not self.sweeps:
                return [values]

            value = self._operand(operands, 0, values)
            finals = self._finals(values)
            if value is None or finals is None:
                return [set_value(values, _LAST, None)]

            return [set_value(values, _LAST, (value + final) & U8) for final in finals]

        if opcode == Opcode1.READ_PORT:
            number = operands[1] if len(operands) > 1 else None
            return [self._write_direct(values, number, None)]

        if opcode in (Opcode1.CHECK_PORT_IMPORT, Opcode1.CHECK_PORT_EXPORT, Opcode1.SYNC_CPU):
            return [self._write_direct(values, FLAG, None)]

        if opcode == Opcode1.PAN_POW_SET:
            for number in range(PAN_ARGUMENTS, PAN_ARGUMENTS + len(DEFAULT_PAN_ARGUMENTS)):
                values = self._store(values, number, None)
            return [values]

        if opcode == Opcode1.JMP or (opcode in _UNKNOWN_BRANCHES and _branches_unknown(operands)):
            # The game's jmp jumps to a stale operand. The others take their target from a register.
            self.gave_up()

        return [values]

    def totals(self, values: Values) -> int | None:
        # After a transpose command notes add only the parent's own transposition until the next tick.
        own, above = values[_TRANSPOSE], values[_ABOVE]
        return None if own is None or above is None else shifted(above, own) | masked((own,))

    def child(self, index: int, values: Values, above: int | None, stack: tuple[Frame, ...]) -> Values | None:
        command = self.code.commands[index]
        assert isinstance(command, Instruction)
        depth = values[_DEPTH]
        assert depth is not None
        flags = command.operands[0] if command.operands else None
        if command.opcode == Opcode1.OPEN_TRACK_BROS:
            # The sibling copies the parent's registers. This walk doesn't keep them.
            if not depth:
                return None

            return None, 0, values[_ABOVE], 0, 0, depth, *(None for _ in self.registers)

        if depth >= MAX_TRACK_DEPTH:
            return None

        inherits = None
        if isinstance(flags, int):
            inherits = bool(flags & CHILD_FROM_REGISTER) or not flags & OWN_REGISTERS_FLAG

        kept: list[int | None] = []
        for number in (BANK_PROGRAM, *self.registers):
            parents = self._register(number, values)
            if number not in INHERITED:
                kept.append(0)
            elif inherits is None:
                kept.append(parents if parents == _initial(number) else None)
            else:
                kept.append(parents if inherits else _initial(number))

        return kept[0], 0, above, 0, 0, depth + 1, *kept[1:]

    def _note(self, index: int, note: Note, values: Values) -> list[Values]:
        finals = self._finals(values)
        tied = values[_TIED]
        pick = values[_PICK]
        if finals is None:
            self._unknown_key(pick)
            return [set_value(set_value(values, _LAST, None), _TIED, note.flags & TIE and 1)]

        outcomes = []
        for final in finals:
            key: int | None = (note.key + final) & U8
            if note.flags & KEY_FROM_REGISTER:
                # The register number already includes the transposition.
                read = self._exchange((note.key + final) & U8, values)
                key = None if read is None else (read + final) & U8

            velocity: int | None = note.velocity
            if note.velocity >= FROM_REGISTER:
                read = self._exchange(note.velocity - FROM_REGISTER, values)
                velocity = None if read is None else read & U8

            played = values[_LAST] if note.flags & SWEEP else key
            # A note after a tied one only changes the pitch of the voice still playing.
            if tied != 1:
                self._play(index, pick, played, velocity)

            after = set_value(values, _LAST, key if self.sweeps else 0)
            outcomes.append(set_value(after, _TIED, (note.flags & TIE and 1) if self.ties else 0))

        return outcomes

    def _play(self, index: int, pick: int | None, key: int | None, velocity: int | None) -> None:
        if pick is None or key is None:
            self._unknown_key(pick)
            return

        if key > MAX_KEY:
            return

        lowest, highest = (0, MAX_VELOCITY) if velocity is None else (min(velocity, MAX_VELOCITY),) * 2
        self.play(index, pick >> 8, pick & U8, key, lowest, highest)

    def _unknown_key(self, pick: int | None) -> None:
        usage = self.usage()
        if pick is None:
            usage.unknown.add(None)
        else:
            usage.add_unknown_key(pick >> 8, pick & U8)

    def _finals(self, values: Values) -> list[int] | None:
        """Return the transpositions the track's notes can have, modulo 256."""
        own, above = values[_TRANSPOSE], values[_ABOVE]
        if own is None or above is None:
            return None

        return [(own + shift) & U8 for shift in transpositions(above)]

    def _register_operation(self, command: Instruction, values: Values) -> list[Values]:
        opcode, operands = command.opcode, command.operands
        at = 0
        first = _int(operands, 0)
        if opcode == Opcode1.REG_TABLE and first is not None and first & LOW_NIBBLE == Opcode1.REG_OP & LOW_NIBBLE:
            at, opcode = 1, Opcode1.REG_OP

        if opcode == Opcode1.REG_TABLE:
            # The table's address comes from an address register.
            return [self._result(values, _int(operands, 1), None, None)]

        if opcode == Opcode1.REG_OP:
            selector = _int(operands, at)
            if selector is None:
                return [self._result(values, _int(operands, at + 1), None, None)]

            source, operation, number = selector & SOURCE_BITS, selector & 0xF0, _int(operands, at + 1)
            value = _NO_VALUE if source == NO_SOURCE else self._source(source, operands, at + 2, values)
        else:
            source, operation, number = opcode & SOURCE_BITS, opcode & 3, _int(operands, 0)
            if opcode == SUBTRACT:
                source, operation = _FROM_REGISTER, SUBTRACT
            value = self._source(source, operands, 1, values)

        if number is None:
            return [self.widened(set_value(set_value(values, _PICK, None), _TRANSPOSE, None))]

        old = self._read_direct(number, values)
        old = None if old is None else _s16(old)
        if opcode == Opcode1.REG_OP:
            outcomes = _operated(operation, source, old, value)
            return [self._result(values, number, result, wide) for result, wide in outcomes]

        if operation == RegOperation.MULTIPLY:
            product = None if old is None or value is None else old * value & U32
            values = self._write_direct(values, 4, None if product is None else product >> 16)
            return [self._write_direct(values, 5, product)]

        if operation == RegOperation.COMPARE:
            return [self._store(values, FLAG, None if old is None or value is None else (old - value) & U16)]

        if operation == RegOperation.ADD:
            if source == _BYTE and value is not None:
                value = _s16(_extend8(value))
            value = None if old is None or value is None else old + value
        elif operation == SUBTRACT:
            value = None if old is None or value is None else old - value

        return [self._result(values, number, value, 0)]

    def _source(self, source: int, operands: tuple[object, ...], at: int, values: Values) -> int | None:
        operand = operands[at] if at < len(operands) else None
        if source == _FROM_REGISTER:
            read = self._read_direct(operand.number, values) if isinstance(operand, Register) else None
            return None if read is None else _s16(read)

        if not isinstance(operand, int):
            return None

        if source == _HIGH_BYTE:
            return _s16(operand << 8)

        return _s16(operand) if source == _WORD else operand

    def _operand(self, operands: tuple[object, ...], at: int, values: Values) -> int | None:
        """Read an operand of a table command, which reads registers in full and ports."""
        operand = operands[at] if at < len(operands) else None
        if isinstance(operand, int):
            return operand

        return self._exchange(operand.number, values) if isinstance(operand, Register) else None

    def _exchange(self, number: int, values: Values) -> int | None:
        if number >= PORT_BASE:
            return None

        if Register1.WIDE <= number < Register1.WIDE + WIDE_COUNT:
            first = WIDE_FIRST + 2 * (number - Register1.WIDE)
            high, low = self._register(first, values), self._register(first + 1, values)
            return None if high is None or low is None else high << 16 | low

        if number == Register1.XY:
            high, low = self._register(4, values), self._register(5, values)
            return None if high is None or low is None else high << 16 | low

        return self._read_direct(number, values)

    def _read_direct(self, number: int, values: Values) -> int | None:
        pick = values[_PICK]
        if number in (Register1.BANK, Register1.PROGRAM):
            return None if pick is None else pick >> 8 if number == Register1.BANK else pick & U8

        if number == Register1.AB:
            high, low = self._register(0, values), self._register(1, values)
            return None if high is None or low is None else (high & U8) << 8 | low & U8

        if number in (Register1.CHILDREN, Register1.STOPPED, Register1.LOOP_COUNT):
            return None

        if not 0 <= number < REGISTERS:
            return 0

        value = self._register(number, values)
        return None if value is None else value & U8 if number < BYTE_REGISTERS else value

    def _register(self, number: int, values: Values) -> int | None:
        if number == BANK_PROGRAM:
            return values[_PICK]

        slot = self.registers.get(number)
        return None if slot is None else values[slot]

    def _store(self, values: Values, number: int, value: int | None) -> Values:
        if number == BANK_PROGRAM:
            return set_value(values, _PICK, value)

        slot = self.registers.get(number)
        return values if slot is None else set_value(values, slot, value)

    def _write_direct(self, values: Values, number: object, value: int | None) -> Values:
        if not isinstance(number, int):
            return self.widened(set_value(values, _PICK, None))

        value = None if value is None else value & U16
        flag = value
        if number < BYTE_REGISTERS:
            value = None if value is None else value & U8
            flag = None if value is None else _extend8(value)
        elif number in (Register1.BANK, Register1.PROGRAM):
            return values
        elif number == Register1.AB:
            values = self._write_direct(values, 0, None if value is None else value >> 8)
            value = None if value is None else value & U8
            number = 1

        if number < REGISTERS:
            values = self._store(values, number, value)

        return self._store(values, FLAG, flag)

    def _result(self, values: Values, number: int | None, value: int | None, wide: int | None) -> Values:
        """Write the result of a register operation like the engine does."""
        if number is None:
            return self.widened(set_value(values, _PICK, None))

        value = None if value is None else value & U16
        flag = value
        pick, priority = values[_PICK], self._register(PRIORITY, values)
        if number < BYTE_REGISTERS:
            value = None if value is None else value & U8
            flag = None if value is None else _extend8(value)
        elif number in (Register1.BANK, Register1.PROGRAM):
            value = flag = _byte_into(pick, value, number == Register1.BANK)
            number = BANK_PROGRAM
        elif number in (Register1.PRIORITY_LOW, Register1.PRIORITY_HIGH):
            value = flag = _byte_into(priority, value, number == Register1.PRIORITY_HIGH)
            number = PRIORITY
        elif number == Register1.AB:
            values = self._write_direct(values, 0, None if value is None else value >> 8)
            value = flag = None if value is None else value & U8
            number = 1
        elif Register1.WIDE <= number < Register1.WIDE + WIDE_COUNT:
            first = WIDE_FIRST + 2 * (number - Register1.WIDE)
            values = self._store(values, first, None if wide is None else wide >> 16 & U16)
            return self._store(values, first + 1, None if wide is None else wide & U16)

        if number < REGISTERS:
            values = self._store(values, number, value)

        return self._store(values, FLAG, flag)


def _operated(operation: int, source: int, old: int | None, value: int | None) -> list[tuple[int | None, int | None]]:
    """Return the results of an A9 operation with the value written to address registers, one per outcome."""
    if operation == _RANDOM:
        divisor = None if value is None else value & U16
        if divisor is None or not 0 < divisor <= MAX_CANDIDATES:
            return [(None, None)]

        # The drawn number also goes to address registers. The walk doesn't know it.
        return [(drawn, None) for drawn in range(divisor)]

    if operation == _NEGATE:
        return [(None if old is None else -old, 0)]

    if operation not in (_SHIFT, _SHIFT_SIGNED, *_LOGIC):
        return [(value, 0)]

    if old is None or value is None:
        return [(None, 0)]

    if operation in (_SHIFT, _SHIFT_SIGNED):
        count = _s16(_extend8(value)) if source == _BYTE else value
        return [(_shift(old & U16 if operation == _SHIFT else old, count), 0)]

    return [(_LOGIC[operation](old, value), 0)]


def _branches_unknown(operands: tuple[object, ...]) -> bool:
    """Whether a call_f or jmp_f takes its target from a register, not from the code."""
    flags = operands[0] if operands else None
    if not isinstance(flags, int):
        return True

    return bool(flags & INDEXED) and (not flags & TABLE_FLAG or bool(flags & BASE_REGISTER))


def _read_registers(commands: Iterable[Item]) -> tuple[int, ...]:
    """Find the registers that bank and program, keys, velocities and transpositions read.

    Registers that operations write them from count too.
    """
    read: set[int] = set()
    changes: list[tuple[int, int]] = []
    for command in commands:
        if isinstance(command, Note):
            if command.flags & KEY_FROM_REGISTER:
                read.add(command.key)
            if command.velocity >= FROM_REGISTER:
                read.add(command.velocity - FROM_REGISTER)
            continue

        if not isinstance(command, Instruction):
            continue

        operands = command.operands
        if command.opcode in (Opcode1.TRANSPOSE, Opcode1.SET_LAST_NOTE, Opcode1.OPEN_TRACK):
            read |= {operand.number for operand in operands if isinstance(operand, Register)}
        elif command.opcode & FAMILY_MASK == REG:
            changes += _changes(command)

    read |= {BANK_PROGRAM, Register1.BANK, Register1.PROGRAM}
    while True:
        read |= _viewed(read)
        more = {source for destination, source in changes if destination in read and source not in read}
        if not more:
            return tuple(sorted(number for number in read if number < REGISTERS and number != BANK_PROGRAM))

        read |= more


def _changes(command: Instruction) -> list[tuple[int, int]]:
    """Return (written, read) register pairs of a register operation."""
    opcode, operands = command.opcode, command.operands
    at = 0
    if opcode == Opcode1.REG_TABLE:
        first = _int(operands, 0)
        if first is None or first & LOW_NIBBLE != Opcode1.REG_OP & LOW_NIBBLE:
            # It loads from a table the walk doesn't read.
            return []

        at, opcode = 1, Opcode1.REG_OP

    if opcode == Opcode1.REG_OP:
        at += 1

    number = _int(operands, at)
    if number is None:
        return []

    sources = [number, *(operand.number for operand in operands[at + 1 :] if isinstance(operand, Register))]
    multiplies = opcode not in (Opcode1.REG_OP, SUBTRACT) and opcode & 3 == RegOperation.MULTIPLY
    return [(written, source) for written in ((4, 5) if multiplies else (number,)) for source in sources]


def _viewed(numbers: set[int]) -> set[int]:
    """Return the registers that views among the numbers read."""
    viewed = set()
    for number in numbers:
        if number == Register1.AB:
            viewed |= {0, 1}
        elif number == Register1.XY:
            viewed |= {4, 5}
        elif Register1.WIDE <= number < Register1.WIDE + WIDE_COUNT:
            first = WIDE_FIRST + 2 * (number - Register1.WIDE)
            viewed |= {first, first + 1}
        elif number in (Register1.BANK, Register1.PROGRAM):
            viewed.add(BANK_PROGRAM)
        elif number in (Register1.PRIORITY_LOW, Register1.PRIORITY_HIGH):
            viewed.add(PRIORITY)

    return viewed


def _initial(number: int) -> int:
    """Return a register's value in a track opened with its own registers."""
    return DEFAULT_BANK_PROGRAM if number == BANK_PROGRAM else _DEFAULTS.get(number, 0)


def _int(operands: tuple[object, ...], at: int) -> int | None:
    operand = operands[at] if at < len(operands) else None
    return operand if isinstance(operand, int) else None


def _byte_into(word: int | None, value: int | None, high: bool) -> int | None:
    if word is None or value is None:
        return None

    return (word & U8) | (value << 8 & 0xFF00) if high else (word & 0xFF00) | (value & U8)


def _shift(value: int, count: int) -> int:
    if count < 0:
        return (-1 if value < 0 else 0) if -count >= 63 else value >> -count

    return value << min(count, 32) & U32


def _extend8(value: int) -> int:
    value &= U8
    return value | 0xFF00 if value & 0x80 else value


def _s16(value: int) -> int:
    value &= U16
    return value - 0x10000 if value & 0x8000 else value


__all__ = ["engine_key_usage", "key_usage"]
