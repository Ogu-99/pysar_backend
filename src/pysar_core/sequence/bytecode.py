import bisect
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import NamedTuple

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.sequence.commands import (
    MAX_KEY,
    S16_OPCODES,
    U8_OPCODES,
    U16_EX_OPCODES,
    VARIABLE_EX_OPCODES,
    AllocTrack,
    Argument,
    Command,
    Data,
    Encoding,
    ExCommand,
    ExOpcode,
    Jump,
    Note,
    Opcode,
    OpenTrack,
    Random,
    Simple,
    Variable,
    encoding_of,
    ends_flow,
)
from pysar_core.sequence.dialect import WII, Dialect

VARIABLE_LENGTH_BYTES = 4
VARIABLE_LENGTH_BITS = 7
VALUE_BITS = (1 << VARIABLE_LENGTH_BITS) - 1
MORE_BYTES = 0x80

# Offsets in the bytecode are 24 bits long
OFFSET_SIZE = 3
MAX_OFFSET = (1 << 8 * OFFSET_SIZE) - 1

# prefixes
_SOURCES: dict[int, type] = {Opcode.RANDOM: Random, Opcode.VARIABLE: Variable}
_TIMES: dict[int, type] = {
    Opcode.TIME: int,
    Opcode.TIME_RANDOM: Random,
    Opcode.TIME_VARIABLE: Variable,
}

# The names of the opcodes and extended opcodes
_NAMES: dict[int, str] = {
    **{opcode: opcode.name.lower() for opcode in Opcode},
    **dict.fromkeys(_TIMES, "time prefix"),
}
_EX_NAMES: dict[int, str] = {opcode: opcode.name.lower() for opcode in ExOpcode}


@dataclass(slots=True)
class Sequence:
    commands: list[Command | Data] = field(default_factory=list)
    labels: dict[str, Command] = field(default_factory=dict)
    dialect: Dialect = WII

    def positions(self) -> dict[Command | Data, int]:
        return {item: index for index, item in enumerate(self.commands)}


#
# Decoding
#


def decode(data: Buffer, labels: Mapping[str, int], dialect: Dialect = WII) -> Sequence:
    decoder = _Decoder(data, dialect)
    for offset in labels.values():
        decoder.follow(offset)

    decoder.follow_jumps()
    gaps = decoder.fill_gaps()
    decoder.link()
    commands = decoder.in_order(gaps)
    named = {name: decoder.command_at(offset) for name, offset in labels.items()}
    return Sequence(commands, named, dialect)


def decode_command(data: Buffer, offset: int, dialect: Dialect = WII) -> tuple[Command, int]:
    """Decode the command at offset and return (decoded_cmd, offset).
       The targets of jumps aren't resolved and stay None"""
    reader = BinaryReader(data, dialect.byte_order)
    reader.seek(offset)
    command, _ = _read_command(reader, dialect)
    return command, reader.pos


def alloctrack_at(data: Buffer, offset: int, dialect: Dialect = WII) -> tuple[AllocTrack, int] | None:
    """Return the alloctrack command at offset.

    Returns None if another command is there or a conditional alloctrack,
    which doesn't always reserve the tracks.

    Raises FormatError if no command can be read there.
    """
    command, end = decode_command(data, offset, dialect)
    if isinstance(command, AllocTrack) and not command.conditional:
        return command, end

    return None


class _Found(NamedTuple):
    command: Command
    # The offset after the command and the offset it jumps to
    end: int
    target: int | None


@dataclass(slots=True)
class _Gap:
    start: int
    stop: int
    commands: dict[int, _Found] | None


class _Decoder:
    def __init__(self, data: Buffer, dialect: Dialect) -> None:
        self.data = data
        self.dialect = dialect
        self.reader = BinaryReader(data, dialect.byte_order)
        self.found: dict[int, _Found] = {}
        self.starts: list[int] = []
        self.waiting: list[tuple[int, int]] = []
        self.broken: set[int] = set()

    def follow(self, start: int) -> None:
        offset = start
        while offset not in self.found:
            if not 0 <= offset < len(self.data):
                raise FormatError("A jump or label points outside the sequence data", offset=offset)

            command, end, target = self.found[offset] = self._decode(offset)
            bisect.insort(self.starts, offset)
            if target is not None:
                self.waiting.append((offset, target))

            if ends_flow(command):
                break

            offset = end

    def follow_jumps(self) -> None:
        while self.waiting:
            jump, target = self.waiting.pop()
            if self._inside_command(target):
                self.broken.add(jump)
            else:
                self.follow(target)

    def _inside_command(self, offset: int) -> bool:
        starts = self.starts
        index = bisect.bisect_left(starts, offset)
        if index < len(starts) and starts[index] == offset:
            return False

        return index > 0 and self.found[starts[index - 1]].end > offset

    def fill_gaps(self) -> list[_Gap]:
        gaps = []
        position = 0
        for offset in sorted(self.found):
            if offset < position:
                raise FormatError("A jump or label points into the middle of a command.", offset=offset)

            if offset > position:
                gaps.append(self._decode_gap(position, offset))

            position = self.found[offset].end

        tail = bytes(self.data[position:]).rstrip(b"\0")
        if tail:
            gaps.append(self._decode_gap(position, position + len(tail)))

        self._drop_broken_jumps(gaps)
        for gap in gaps:
            self.found.update(gap.commands or {})

        return gaps

    def command_at(self, offset: int) -> Command:
        if offset not in self.found:
            raise FormatError("A label points to a place that isn't the start of a command.", offset=offset)

        if offset in self.broken:
            raise FormatError("A label points to a jump into the middle of a command.", offset=offset)

        return self.found[offset].command

    def _decode(self, offset: int) -> _Found:
        self.reader.seek(offset)
        command, target = _read_command(self.reader, self.dialect)
        return _Found(command, self.reader.pos, target)

    def _decode_gap(self, start: int, stop: int) -> _Gap:
        commands: dict[int, _Found] = {}
        offset = start
        try:
            while offset < stop:
                commands[offset] = found = self._decode(offset)
                offset = found.end
        except (FormatError, UnsupportedError):
            return _Gap(start, stop, None)

        return _Gap(start, stop, commands if offset == stop else None)

    def _drop_broken_jumps(self, gaps: list[_Gap]) -> None:
        changed = True
        while changed:
            starts = set(self.found)
            for gap in gaps:
                starts.update(gap.commands or {})

            changed = False
            for gap in gaps:
                if gap.commands is None:
                    continue

                targets = {found.target for found in gap.commands.values()}
                targets.discard(None)
                if not targets <= starts:
                    gap.commands = None
                    changed = True

    def link(self) -> None:
        for offset, (command, _, target) in self.found.items():
            broken = offset in self.broken
            if isinstance(command, Jump | OpenTrack) and target is not None and not broken:
                command.target = self.command_at(target)

    def in_order(self, gaps: list[_Gap]) -> list[Command | Data]:
        # Copy raw bytes so they do not retain a view of the whole source file.
        items: dict[int, Command | Data] = {}
        for offset, (command, end, _) in self.found.items():
            broken = offset in self.broken
            items[offset] = Data(bytes(self.data[offset:end])) if broken else command

        for gap in gaps:
            if gap.commands is None:
                items[gap.start] = Data(bytes(self.data[gap.start : gap.stop]))

        return [items[offset] for offset in sorted(items)]


class _Arguments:
    def __init__(self, reader: BinaryReader, source: type | None) -> None:
        self.reader = reader
        self.source = source
        self.used = False

    def read(self, encoding: Encoding | None) -> Argument:
        self.used = True
        if self.source is Random:
            return Random(self.reader.s16(), self.reader.s16())

        if self.source is Variable:
            return Variable(self.reader.u8())

        return _read_value(self.reader, encoding)


def _read_command(reader: BinaryReader, dialect: Dialect) -> tuple[Command, int | None]:
    start = reader.pos
    opcode, ex_opcode = _read_opcode(reader, dialect)
    conditional = opcode == Opcode.IF
    if conditional:
        opcode, ex_opcode = _read_opcode(reader, dialect)

    time_kind = _TIMES.get(opcode)
    if time_kind is not None:
        opcode, ex_opcode = _read_opcode(reader, dialect)

    source = _SOURCES.get(opcode)
    if source is not None:
        opcode, ex_opcode = _read_opcode(reader, dialect)

    arguments = _Arguments(reader, source)
    command: Command
    target = None
    if opcode <= MAX_KEY:
        velocity = reader.u8()
        length = arguments.read(Encoding.VARIABLE_LENGTH)
        command = Note(opcode, velocity, length)
    elif opcode in (Opcode.WAIT, Opcode.PRG):
        command = Simple(opcode, arguments.read(Encoding.VARIABLE_LENGTH))
    elif opcode == Opcode.OPEN_TRACK:
        command = OpenTrack(reader.u8())
        target = reader.u24()
    elif opcode in (Opcode.JUMP, Opcode.CALL):
        command = Jump(opcode)
        target = reader.u24()
    elif opcode in U8_OPCODES or opcode in S16_OPCODES:
        command = Simple(opcode, arguments.read(encoding_of(opcode)))
        if time_kind is not None and opcode in U8_OPCODES:
            command.time = _read_time(reader, time_kind)
            time_kind = None
    elif opcode == Opcode.EX_COMMAND:
        command = _read_ex_command(reader, arguments, dialect, ex_opcode)
    elif opcode == Opcode.ALLOC_TRACK:
        command = AllocTrack(reader.u16())
    else:
        command = Simple(opcode)

    if opcode == Opcode.IF or time_kind is not None or (source is not None and not arguments.used):
        raise UnsupportedError("A prefix on a command that doesn't take it isn't supported", offset=start)

    command.conditional = conditional
    return command, target


def _read_opcode(reader: BinaryReader, dialect: Dialect) -> tuple[int, int | None]:
    # Nitro stores variable operations as top-level opcodes. Normalize them
    # to extended commands so every dialect uses the same command types.
    start = reader.pos
    byte = reader.u8()
    opcodes = dialect.opcodes
    if opcodes is None or byte <= MAX_KEY:
        return byte, None

    opcode = opcodes.by_byte.get(byte)
    if opcode is not None:
        return opcode, None

    ex_opcode = opcodes.ex_by_byte.get(byte)
    if ex_opcode is not None:
        return Opcode.EX_COMMAND, ex_opcode

    raise UnsupportedError(f"0x{byte:02X} isn't the opcode of a command of the {dialect.name}", offset=start)


def _read_ex_command(
    reader: BinaryReader,
    arguments: _Arguments,
    dialect: Dialect,
    ex_opcode: int | None,
) -> ExCommand:
    opcode = reader.u8() if ex_opcode is None else ex_opcode
    if opcode in VARIABLE_EX_OPCODES:
        variable = reader.u8()
        return ExCommand(opcode, variable, arguments.read(Encoding.S16))

    if opcode in U16_EX_OPCODES:
        return ExCommand(opcode, argument=arguments.read(Encoding.U16))

    # The game reads the byte itself so no prefix can replace it
    if opcode in dialect.byte_ex_opcodes:
        return ExCommand(opcode, argument=reader.u8())

    return ExCommand(opcode)


def _read_time(reader: BinaryReader, kind: type) -> Argument:
    if kind is Random:
        return Random(reader.s16(), reader.s16())

    if kind is Variable:
        return Variable(reader.u8())

    return reader.s16()


def _read_value(reader: BinaryReader, encoding: Encoding | None) -> int:
    if encoding is Encoding.U8:
        return reader.u8()

    if encoding is Encoding.S8:
        return reader.s8()

    if encoding is Encoding.U16:
        return reader.u16()

    if encoding is Encoding.S16:
        return reader.s16()

    start = reader.pos
    value = 0
    for _ in range(VARIABLE_LENGTH_BYTES):
        byte = reader.u8()
        value = value << VARIABLE_LENGTH_BITS | byte & VALUE_BITS
        if not byte & MORE_BYTES:
            return value

    raise FormatError("A variable length number is too long.", offset=start)


#
# Encoding
#


def encode(sequence: Sequence) -> tuple[bytes, dict[str, int]]:
    encoder = _Encoder(sequence.commands, sequence.dialect)
    labels = sequence.labels.items()
    label_offsets = {name: encoder.offset_of(command) for name, command in labels}
    return encoder.writer.getvalue(), label_offsets


def command_offsets(sequence: Sequence) -> list[int]:
    return _Encoder(sequence.commands, sequence.dialect).offsets


def encode_command(command: Command, dialect: Dialect = WII) -> bytes:
    if isinstance(command, Jump | OpenTrack):
        raise WriteError("A jump can only be encoded as part of a sequence.")

    return _Encoder([command], dialect).writer.getvalue()


class _Encoder:
    def __init__(self, items: list[Command | Data], dialect: Dialect) -> None:
        self.writer = BinaryWriter(dialect.byte_order)

        self.offsets: list[int] = []
        self._offsets_by_item: dict[Command | Data, int] = {}

        jumps: list[tuple[int, Command | None]] = []

        for item in items:
            if item in self._offsets_by_item:
                raise WriteError("A sequence cannot contain the same item more than once")

            self.offsets.append(self.writer.pos)
            self._offsets_by_item[item] = self.writer.pos
            if isinstance(item, Data):
                self.writer.write(item.data)
            else:
                _write_command(self.writer, item, jumps, dialect)

        order = dialect.byte_order.int_order
        for position, target in jumps:
            offset = self.offset_of(target).to_bytes(OFFSET_SIZE, order)
            self.writer.write_at(position, offset)

    def offset_of(self, command: Command | None) -> int:
        if command is None or command not in self._offsets_by_item:
            raise WriteError("A jump or label points to a command outside the sequence")

        offset = self._offsets_by_item[command]
        if offset > MAX_OFFSET:
            raise WriteError(f"The sequence is too long for offsets of {OFFSET_SIZE} bytes")

        return offset


def _write_command(
    writer: BinaryWriter,
    command: Command,
    jumps: list[tuple[int, Command | None]],
    dialect: Dialect,
) -> None:
    if command.conditional:
        _write_opcode(writer, Opcode.IF, dialect)

    if isinstance(command, Simple) and command.time is not None:
        _write_opcode(writer, _time_prefix(command.time), dialect)

    argument = _main_argument(command)
    if isinstance(argument, Random):
        _write_opcode(writer, Opcode.RANDOM, dialect)
    elif isinstance(argument, Variable):
        _write_opcode(writer, Opcode.VARIABLE, dialect)

    if isinstance(command, Note):
        if not 0 <= command.key <= MAX_KEY:
            raise WriteError(f"Key {command.key} is outside the notes 0 to {MAX_KEY}.")

        writer.u8(command.key)
        writer.u8(command.velocity)
        _write_argument(writer, command.length, Encoding.VARIABLE_LENGTH)
    elif isinstance(command, Jump | OpenTrack):
        _write_jump(writer, command, jumps, dialect)
    elif isinstance(command, AllocTrack):
        _write_opcode(writer, Opcode.ALLOC_TRACK, dialect)
        writer.u16(command.tracks)
    elif isinstance(command, ExCommand):
        _write_ex_command(writer, command, dialect)
    elif isinstance(command, Simple):
        _write_simple(writer, command, dialect)
    else:
        raise WriteError(f"The command type {type(command).__name__} is unknown.")


def _write_opcode(writer: BinaryWriter, opcode: int, dialect: Dialect) -> None:
    opcodes = dialect.opcodes
    if opcodes is not None:
        byte = opcodes.bytes.get(opcode)
        if byte is None:
            name = _NAMES.get(opcode, f"opcode 0x{opcode:02X}")
            raise WriteError(f"The {dialect.name}'s sequences have no {name}.")

        opcode = byte

    writer.u8(opcode)


def _main_argument(command: Command) -> Argument | None:
    if isinstance(command, Note):
        return command.length

    if isinstance(command, Simple | ExCommand):
        return command.argument

    return None


def _write_jump(
    writer: BinaryWriter,
    command: Jump | OpenTrack,
    jumps: list[tuple[int, Command | None]],
    dialect: Dialect,
) -> None:
    if isinstance(command, OpenTrack):
        _write_opcode(writer, Opcode.OPEN_TRACK, dialect)
        writer.u8(command.track)
    else:
        if command.opcode not in (Opcode.JUMP, Opcode.CALL):
            raise WriteError("A jump command must use the JUMP or CALL opcode.")

        _write_opcode(writer, command.opcode, dialect)

    # The offset is filled in once every command has one
    jumps.append((writer.pos, command.target))
    writer.zeros(OFFSET_SIZE)


def _write_ex_command(writer: BinaryWriter, command: ExCommand, dialect: Dialect) -> None:
    if command.variable is not None and command.opcode not in VARIABLE_EX_OPCODES:
        raise WriteError(f"Extended command 0x{command.opcode:02X} takes no variable.")

    if command.opcode in dialect.byte_ex_opcodes:
        if not isinstance(command.argument, int):
            raise WriteError(f"Extended command 0x{command.opcode:02X} needs a byte, which no prefix can replace")

        writer.u8(Opcode.EX_COMMAND)
        writer.u8(command.opcode)
        writer.u8(command.argument)
        return

    _write_ex_opcode(writer, command.opcode, dialect)
    if command.opcode in VARIABLE_EX_OPCODES:
        if command.variable is None or command.argument is None:
            raise WriteError(f"Extended command 0x{command.opcode:02X} needs a variable")

        writer.u8(command.variable)
        _write_argument(writer, command.argument, Encoding.S16)
    elif command.opcode in U16_EX_OPCODES:
        if command.argument is None:
            raise WriteError(f"Extended command 0x{command.opcode:02X} needs an argument")

        _write_argument(writer, command.argument, Encoding.U16)
    elif command.argument is not None:
        raise WriteError(f"Extended command 0x{command.opcode:02X} takes no argument")


def _write_ex_opcode(writer: BinaryWriter, opcode: int, dialect: Dialect) -> None:
    opcodes = dialect.opcodes
    if opcodes is None:
        writer.u8(Opcode.EX_COMMAND)
        writer.u8(opcode)
        return

    # The DS's commands with variables have opcodes of their own
    byte = opcodes.ex_bytes.get(opcode)
    if byte is None:
        name = _EX_NAMES.get(opcode, f"extended opcode 0x{opcode:02X}")
        raise WriteError(f"The {dialect.name}'s sequences have no {name}.")

    writer.u8(byte)


def _write_simple(writer: BinaryWriter, command: Simple, dialect: Dialect) -> None:
    opcode = command.opcode
    if opcode <= MAX_KEY or opcode in _OWN_KINDS:
        raise WriteError(f"Opcode 0x{opcode:02X} needs its own kind of command.")

    if command.time is not None and opcode not in U8_OPCODES:
        raise WriteError(f"Command 0x{opcode:02X} can't take a time.")

    encoding = encoding_of(opcode)
    if encoding is None:
        if command.argument is not None:
            raise WriteError(f"Command 0x{opcode:02X} takes no argument.")

        _write_opcode(writer, opcode, dialect)
        return

    if command.argument is None:
        raise WriteError(f"Command 0x{opcode:02X} needs an argument.")

    _write_opcode(writer, opcode, dialect)
    _write_argument(writer, command.argument, encoding)
    if command.time is not None:
        _write_argument(writer, command.time, Encoding.S16)


_OWN_KINDS = frozenset(
    {
        Opcode.OPEN_TRACK,
        Opcode.JUMP,
        Opcode.CALL,
        Opcode.EX_COMMAND,
        Opcode.ALLOC_TRACK,
        *_SOURCES,
        *_TIMES,
        Opcode.IF,
    }
)


def _time_prefix(time: Argument) -> int:
    if isinstance(time, Random):
        return Opcode.TIME_RANDOM

    if isinstance(time, Variable):
        return Opcode.TIME_VARIABLE

    return Opcode.TIME


def _write_argument(
    writer: BinaryWriter, argument: Argument, encoding: Encoding
) -> None:
    if isinstance(argument, Random):
        writer.s16(argument.minimum)
        writer.s16(argument.maximum)
    elif isinstance(argument, Variable):
        writer.u8(argument.number)
    elif encoding is Encoding.U8:
        writer.u8(argument)
    elif encoding is Encoding.S8:
        writer.s8(argument)
    elif encoding is Encoding.U16:
        writer.u16(argument)
    elif encoding is Encoding.S16:
        writer.s16(argument)
    else:
        writer.write(_variable_length(argument))


def _variable_length(value: int) -> bytes:
    if not 0 <= value <= Encoding.VARIABLE_LENGTH.maximum:
        raise WriteError(f"{value} doesn't fit into a variable length number.")

    groups = []
    while True:
        groups.append(value & VALUE_BITS)
        value >>= VARIABLE_LENGTH_BITS
        if not value:
            break

    # The most significant group comes first and all but the last are marked
    groups.reverse()
    return bytes([group | MORE_BYTES for group in groups[:-1]] + [groups[-1]])
