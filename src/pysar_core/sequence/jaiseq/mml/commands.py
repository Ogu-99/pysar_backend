"""Parse individual JaiSeq MML commands and operands.

CommandReader converts one source line into an item plus unresolved label references. It validates the operand forms
allowed by the selected dialect. The reading module resolves labels and collects line-specific mistakes.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass, field

from pysar_core.errors import PysarCoreError, WriteError
from pysar_core.sequence.commands import Command, Data
from pysar_core.sequence.jaiseq.bytecode import encode_command
from pysar_core.sequence.jaiseq.commands import (
    GATE_VOICE,
    SWEEP,
    TIE,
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
from pysar_core.sequence.jaiseq.jaudio1 import stored as stored1
from pysar_core.sequence.jaiseq.jaudio1.opcodes import TABLE, Opcode1
from pysar_core.sequence.jaiseq.mml.items import FROM_REGISTER, length_size_1, words_of
from pysar_core.sequence.jaiseq.mml.vocabulary import ALIASES
from pysar_core.sequence.jaiseq.stored import VARIABLE_LENGTH_BITS, covered_operands, read_command, stored_types
from pysar_core.sequence.mml.commands import MAX_NUMBER_LENGTH, Mistake, evaluate
from pysar_core.sequence.mml.names import key_of

_REGISTER = re.compile(r"r([0-9]{1,3})")
_LABEL = re.compile(r"(?:::)?[^\s:,]+")
_OPCODE = re.compile(r"op_([0-9a-f]{2})")

OPTIONS = ("voice", "gate", "bytes", "release", "prefix", "tie", "sweep")
_VALUED = frozenset(OPTIONS[:5])
_MAX_BYTE = 0xFF
_MAX_KEY = 0x7F
_BITS = {OperandType.U8: 8, OperandType.U16: 16, OperandType.U24: 24}

PENDING = Data(b"")
PENDING_TARGET: Command = Instruction()


@dataclass(slots=True)
class Read:
    item: Item
    references: list[tuple[int, str, Points]] = field(default_factory=list)


_Reader = Callable[[str], Read]


class CommandReader:
    def __init__(self, dialect: JaiDialect) -> None:
        self.dialect = dialect
        self.first_generation = dialect.generation == 1
        self.constants = words_of(dialect).constants
        self.opcodes = {info.name: opcode for opcode, info in dialect.commands.items()}
        self._readers: dict[str, _Reader] = {}

    def read(self, code: str) -> Read:
        parts = code.split(None, 1)
        word = parts[0]
        reader = self._readers.get(word)
        if reader is None:
            reader = self._readers[word] = self._reader_of(word)

        return reader(parts[1] if len(parts) > 1 else "")

    def _reader_of(self, word: str) -> _Reader:
        try:
            return self._known_reader(word)
        except Mistake as mistake:
            message = str(mistake)

            def refuse(rest: str) -> Read:
                raise Mistake(message)

            return refuse

    def _known_reader(self, word: str) -> _Reader:
        name = word.lower()
        alias = ALIASES.get(name)
        if alias is not None and alias in self.opcodes:
            name = alias

        fixed: dict[str, _Reader] = {
            "data": self._data,
            "table": self._table,
            "raw": self._raw,
            "voice_off": self._note_off,
            "wait": self._wait,
            "printf": self._printf,
        }
        if name in fixed:
            return fixed[name]

        key = key_of(name)
        if key is not None:
            return self._note_reader(word, key, from_register=False)

        found = _REGISTER.fullmatch(name)
        if found is not None and self.first_generation:
            return self._note_reader(word, int(found.group(1)), from_register=True)

        if name in self.dialect.extended.values():
            extended = next(code for code, each in self.dialect.extended.items() if each == name)
            return lambda rest: self._extended(word, rest, extended)

        opcode = self.opcodes.get(name)
        if opcode is None:
            opcode = self._unknown_opcode(word, name)

        info = self.dialect.info(opcode)
        if info.layout is Layout.EXTENDED:
            return lambda rest: self._extended(word, rest, None)

        if info.layout is not Layout.OPERANDS and info.layout is not Layout.CUSTOM:
            raise Mistake(f"unknown command {word!r}")

        return lambda rest: self._instruction(word, opcode, info, rest)

    def _unknown_opcode(self, word: str, name: str) -> int:
        found = _OPCODE.fullmatch(name)
        if found is None:
            raise Mistake(f"unknown command {word!r}")

        opcode = int(found.group(1), 16)
        dialect = self.dialect
        if opcode < dialect.first_opcode or opcode in dialect.prefixes:
            raise Mistake(f"command {word!r} is unavailable in {dialect.name!r}")

        if opcode in dialect.commands:
            raise Mistake(f"opcode {word!r} has a named command. Use {dialect.info(opcode).name!r}")

        return opcode

    def _note_reader(self, word: str, key: int, *, from_register: bool) -> _Reader:
        if not 0 <= key <= _MAX_KEY:
            what = "register" if from_register else "key"
            raise Mistake(f"{what} for {word!r} must be 0..{_MAX_KEY}, got {key!r}")

        if self.first_generation:
            return lambda rest: Read(self._note_1(word, key, from_register, rest))

        return lambda rest: Read(self._note_2(word, key, rest))

    def _note_2(self, word: str, key: int, rest: str) -> Note:
        texts = _texts(rest)
        if len(texts) == 2 and texts[1].startswith("voice "):
            velocity = _plain(texts[0])
            voice = _plain(texts[1][6:].strip())
            in_range = velocity is not None and velocity <= _MAX_BYTE
            if in_range and voice is not None and GATE_VOICE < voice < VOICES:
                assert velocity is not None
                return Note(key, voice, velocity, None)

        arguments, options = _split(word, texts, ("voice", "tie", "sweep", "bytes"))
        velocity = self._number_in(arguments, 0, "velocity", word, 0, _MAX_BYTE)
        if "voice" in options:
            _expect(word, arguments, 1, "a velocity and a voice")
            _only(word, options, ("voice",), "voice notes")
            voice = self._value_in(options["voice"], "voice", 1, VOICES - 1)
            return Note(key, voice, velocity, None)

        _expect(word, arguments, 2, "a velocity and a length")
        most = (1 << VARIABLE_LENGTH_BITS * self.dialect.variable_length_bytes) - 1
        length = self._number_in(arguments, 1, "length", word, 0, most)
        flags = (SWEEP if "sweep" in options else 0) | (TIE if "tie" in options else 0)
        size = None
        if "bytes" in options:
            needed = _variable_length_size(length)
            most_bytes = self.dialect.variable_length_bytes
            size = self._value_in(options["bytes"], "bytes", needed, most_bytes)
            size = None if size == needed else size

        return Note(key, flags, velocity, length, size)

    def _note_1(self, word: str, key: int, from_register: bool, rest: str) -> Note:
        texts = _texts(rest)
        known = ("voice", "gate", "bytes", "tie", "sweep")
        arguments, options = _split(word, texts, known)
        flags = stored1.KEY_FROM_REGISTER if from_register else 0
        velocity = self._byte_or_register(arguments, 0, "velocity", word)
        if "voice" in options:
            _expect(word, arguments, 1, "a velocity and a voice")
            _only(word, options, ("voice",), "voice notes")
            voice = options["voice"]
            found = _REGISTER.fullmatch(voice.strip())
            if found is not None:
                number = int(found.group(1))
                if number >= VOICES - 1:
                    raise Mistake(f"voice register must be 0..{VOICES - 2}, got {voice!r}")

                flags |= stored1.VOICE_FROM_REGISTER | number + 1
            else:
                flags |= self._value_in(voice, "voice", 1, VOICES - 1)

            return Note(key, flags, velocity, None)

        _expect(word, arguments, 2, "a velocity and a length")
        length_text = arguments[1]
        found = _REGISTER.fullmatch(length_text)
        if found is not None:
            length = FROM_REGISTER + self._register_number(found, 0x7F)
            size = 1
        else:
            length = self._number_in(arguments, 1, "length", word, 0, 0xFFFFFF)
            size = length_size_1(length)

        if "bytes" in options:
            stored = self._value_in(options["bytes"], "bytes", 0, 3)
            if found is not None and stored != 1:
                raise Mistake("register-sourced note lengths require a one-byte encoding")

            if found is None and not _fits_1(length, stored):
                raise Mistake(f"note length {length!r} does not fit {stored} bytes")

            size = stored

        flags |= size << stored1.LENGTH_SIZE_SHIFT
        flags |= stored1.SWEEP if "sweep" in options else 0
        flags |= stored1.TIE if "tie" in options else 0
        gate = 100
        if "gate" in options:
            gate = self._byte_or_register([options["gate"]], 0, "gate", word)

        return Note(key, flags, velocity, length, gate=gate)

    def _byte_or_register(self, texts: list[str], index: int, what: str, word: str) -> int:
        if index >= len(texts):
            raise Mistake(f"command {word!r} requires a {what}")

        found = _REGISTER.fullmatch(texts[index])
        if found is not None:
            return FROM_REGISTER + self._register_number(found, 0x7F)

        return self._number_in(texts, index, what, word, 0, FROM_REGISTER - 1)

    def _note_off(self, rest: str) -> Read:
        texts = _texts(rest)
        if len(texts) == 1:
            voice = _plain(texts[0])
            if voice is not None and 0 < voice < VOICES:
                return Read(NoteOff(voice))

        known = ("release",) if self.first_generation else ()
        arguments, options = _split("voice_off", texts, known)
        _expect("voice_off", arguments, 1, "a voice")
        lowest = 1 if self.first_generation else 0
        voice = self._number_in(arguments, 0, "voice", "voice_off", lowest, VOICES - 1)
        release = None
        if "release" in options:
            release = self._value_in(options["release"], "release", 0, _MAX_BYTE)

        return Read(NoteOff(voice, release=release))

    def _wait(self, rest: str) -> Read:
        texts = _texts(rest)
        if len(texts) == 1:
            ticks = _plain(texts[0])
            if ticks is not None and ticks <= 0xFFFF:
                return Read(Wait(ticks))

        if self.first_generation:
            arguments, options = _split("wait", texts, ("bytes",))
            _expect("wait", arguments, 1, "a number of ticks")
            if self._number(arguments[0]) > 0xFFFF:
                raise Mistake("wait duration exceeds 65535 ticks. Use wait_3 for longer waits")

            ticks = self._number_in(arguments, 0, "ticks", "wait", 0, 0xFFFF)
            size = None
            if "bytes" in options:
                needed = 1 if ticks <= _MAX_BYTE else 2
                size = self._value_in(options["bytes"], "bytes", needed, 2)
                size = None if size == needed else size

            return Read(Wait(ticks, size))

        arguments, options = _split("wait", texts, ("bytes", "prefix"))
        _expect("wait", arguments, 1, "a number of ticks")
        most_bytes = self.dialect.variable_length_bytes
        most = (1 << VARIABLE_LENGTH_BITS * most_bytes) - 1
        ticks = self._number_in(arguments, 0, "ticks", "wait", 0, most)
        size = None
        if "bytes" in options:
            needed = _variable_length_size(ticks)
            size = self._value_in(options["bytes"], "bytes", needed, most_bytes)
            size = None if size == needed else size

        return Read(Wait(ticks, size, self._prefix(options)))

    def _data(self, rest: str) -> Read:
        return Read(Data(_hex_bytes(rest, "data")))

    def _raw(self, rest: str) -> Read:
        data = _hex_bytes(rest, "raw")
        try:
            found = read_command(memoryview(data), 0, self.dialect)
        except PysarCoreError as error:
            raise Mistake(f"cannot decode raw command bytes {data.hex(' ')!r}") from error

        if found.end != len(data):
            raise Mistake("raw requires exactly one command. Use data for uninterpreted bytes")

        if found.addresses:
            raise Mistake("raw cannot preserve address operands. Write the command with label references")

        return Read(found.command)

    def _table(self, rest: str) -> Read:
        names = _texts(rest)
        references = []
        for index, name in enumerate(names):
            _check_label(name)
            references.append((index, name, Points.CODE))

        table = JumpTable([PENDING_TARGET] * len(names))
        return Read(table, references)

    def _printf(self, rest: str) -> Read:
        text, after = _string(rest)
        texts = _texts(after.strip().removeprefix(",")) if after.strip() else []
        arguments, options = _split("printf", texts, ("prefix",))
        values = tuple(
            self._number_in(arguments, index, "value", "printf", 0, _MAX_BYTE) for index in range(len(arguments))
        )
        command = Printf(text, values, self._prefix(options))
        try:
            encode_command(command, self.dialect)
        except WriteError as error:
            raise Mistake(f"cannot encode printf text {text!r} with {len(values)} operands") from error

        return Read(command)

    def _extended(self, word: str, rest: str, opcode: int | None) -> Read:
        texts = _texts(rest)
        arguments, options = _split(word, texts, ("prefix",))
        if opcode is None:
            _expect(word, arguments, 1, "an extended opcode")
            most = self.dialect.extended_count - 1
            opcode = self._number_in(arguments, 0, "opcode", word, 0, most)
        else:
            _expect(word, arguments, 0, "no arguments")

        return Read(Extended(opcode, self._prefix(options)))

    def _instruction(self, word: str, opcode: int, info: CommandInfo, rest: str) -> Read:
        texts = _texts(rest)
        arguments, options = _split(word, texts, ("prefix",))
        prefix = self._prefix(options)
        if prefix is not None and opcode < TABLE and self.first_generation:
            raise Mistake(f"command {word!r} does not accept a register prefix")

        kinds = list(info.operands)
        points = {index: info.points for index in info.addresses if info.points}
        stored: list[OperandType] = []
        if info.layout is Layout.CUSTOM:
            kinds, points = self._custom_kinds(word, opcode, arguments)
        else:
            covered = 0 if prefix is None else covered_operands(prefix)
            stored = stored_types(info, covered)

        if len(arguments) != len(kinds):
            count = len(kinds)
            noun = "argument" if count == 1 else "arguments"
            raise Mistake(f"command {word!r} requires {count} {noun}, got {len(arguments)}")

        operands: list[Operand] = []
        references = []
        for index, (text, kind) in enumerate(zip(arguments, kinds, strict=True)):
            found = _REGISTER.fullmatch(text)
            if found is not None:
                if info.layout is Layout.CUSTOM and kind is not OperandType.REGISTER:
                    raise Mistake(f"argument {index + 1} of {word!r} cannot be a register")

                operands.append(Register(self._register_number(found, _MAX_BYTE)))
            elif index in points:
                _check_label(text)
                references.append((index, text, points[index]))
                operands.append(PENDING)
            elif kind is OperandType.REGISTER:
                raise Mistake(f"argument {index + 1} of {word!r} must name a register such as r4")
            else:
                operands.append(self._operand(text, kind, index, word))

        if info.layout is not Layout.CUSTOM:
            self._check_registers(word, operands, stored, prefix)

        return Read(Instruction(opcode, tuple(operands), prefix), references)

    def _custom_kinds(
        self, word: str, opcode: int, arguments: list[str]
    ) -> tuple[list[OperandType], dict[int, Points]]:
        if not arguments:
            raise Mistake(f"command {word!r} requires arguments")

        first = self._operand(arguments[0], OperandType.U8, 0, word)
        second = 0
        if opcode == Opcode1.REG_TABLE and stored1.is_reg_op(first) and len(arguments) > 1:
            second = self._operand(arguments[1], OperandType.U8, 1, word)

        kinds = list(stored1.custom_operands(opcode, first, second))
        return kinds, stored1.custom_points(opcode, first)

    def _check_registers(
        self, word: str, operands: list[Operand], stored: list[OperandType], prefix: bytes | None
    ) -> None:
        if prefix is None:
            return

        for index, (operand, kind) in enumerate(zip(operands, stored, strict=False)):
            is_register = isinstance(operand, Register)
            if (kind is OperandType.REGISTER) != is_register:
                which = "covers" if kind is OperandType.REGISTER else "doesn't cover"
                raise Mistake(f"prefix of {word!r} {which} argument {index + 1}. Its register form does not match")

    def _operand(self, text: str, kind: OperandType, index: int, word: str) -> int:
        bits = _BITS[kind]
        value = self._number(text)
        lowest = -(1 << bits - 1) if kind is not OperandType.U24 else 0
        if not lowest <= value < 1 << bits:
            raise Mistake(f"argument {index + 1} of {word!r} must be {lowest}..{(1 << bits) - 1}, got {text!r}")

        return value & (1 << bits) - 1

    def _prefix(self, options: dict[str, str]) -> bytes | None:
        if "prefix" not in options:
            return None

        value = self._value_in(options["prefix"], "prefix", 0, 0xFFFF)
        prefix = bytes((value >> 8, value & _MAX_BYTE))
        if prefix[0] not in self.dialect.prefixes:
            low, high = self.dialect.prefixes.start, self.dialect.prefixes.stop - 1
            raise Mistake(f"register prefix must start with 0x{low:02x}..0x{high:02x}, got {prefix.hex(' ')!r}")

        return prefix

    def _number(self, text: str) -> int:
        number = _plain(text)
        if number is None:
            number = key_of(text)

        if number is None:
            number = evaluate(text, self.constants)

        return number

    def _number_in(self, texts: list[str], index: int, what: str, word: str, low: int, high: int) -> int:
        if index >= len(texts):
            raise Mistake(f"command {word!r} requires a {what}")

        text = texts[index]
        value = self._number(text)
        if not low <= value <= high:
            raise Mistake(f"{what} must be {low}..{high}, got {text!r}")

        return value

    def _value_in(self, text: str, what: str, low: int, high: int) -> int:
        return self._number_in([text.strip()], 0, what, what, low, high)

    def _register_number(self, found: re.Match[str], high: int) -> int:
        number = int(found.group(1))
        if number > high:
            raise Mistake(f"register must be 0..{high}, got {number!r}")

        return number


def _texts(rest: str) -> list[str]:
    return [text.strip() for text in rest.split(",")] if rest else []


def _split(word: str, texts: list[str], known: tuple[str, ...]) -> tuple[list[str], dict[str, str]]:
    arguments: list[str] = []
    options: dict[str, str] = {}
    for text in texts:
        option, _, value = text.partition(" ")
        if option not in OPTIONS:
            if options:
                raise Mistake(f"options for {word!r} must follow its positional arguments")

            arguments.append(text)
            continue

        if option not in known:
            raise Mistake(f"command {word!r} has no option {option!r}")

        if option in options:
            raise Mistake(f"option {option!r} is repeated")

        if (option in _VALUED) != bool(value.strip()):
            needs = "needs a value" if option in _VALUED else "takes no value"
            raise Mistake(f"option {option!r} {needs}")

        options[option] = value.strip()

    return arguments, options


def _expect(word: str, arguments: list[str], count: int, what: str) -> None:
    if len(arguments) != count:
        raise Mistake(f"command {word!r} requires {what}, got {len(arguments)} arguments")


def _only(word: str, options: dict[str, str], allowed: tuple[str, ...], what: str) -> None:
    for option in options:
        if option not in allowed:
            raise Mistake(f"{what} in {word!r} do not accept option {option!r}")


def _plain(text: str) -> int | None:
    if text.isdigit() and text.isascii() and len(text) <= MAX_NUMBER_LENGTH:
        return int(text)

    return None


def _check_label(name: str) -> None:
    if not _LABEL.fullmatch(name):
        raise Mistake(f"invalid label name {name!r}")


def _hex_bytes(text: str, word: str) -> bytes:
    digits = re.sub(r"[\s,]", "", text)
    if digits[:2].lower() == "0x":
        digits = digits[2:]

    try:
        data = bytes.fromhex(digits)
    except ValueError as error:
        raise Mistake(f"command {word!r} requires hexadecimal byte pairs, got {text!r}") from error

    if not data:
        raise Mistake(f"command {word!r} requires at least one byte")

    return data


def _string(rest: str) -> tuple[bytes, str]:
    text = rest.lstrip()
    if not text.startswith('"'):
        raise Mistake("printf requires a quoted text argument")

    out = bytearray()
    position = 1
    while position < len(text):
        character = text[position]
        if character == '"':
            return bytes(out), text[position + 1 :]

        if character == "\\":
            escape = text[position + 1 : position + 2]
            if escape == "x":
                digits = text[position + 2 : position + 4]
                if re.fullmatch(r"[0-9a-fA-F]{2}", digits) is None:
                    raise Mistake("\\x escape requires two hexadecimal digits")

                out.append(int(digits, 16))
                position += 4
                continue

            if escape not in ('"', "\\"):
                raise Mistake("unsupported string escape. Use a quote or backslash or hexadecimal byte escape")

            out.append(ord(escape))
            position += 2
            continue

        out.append(ord(character))
        position += 1

    raise Mistake("printf text has no closing quote")


def _variable_length_size(value: int) -> int:
    return max(1, -(-value.bit_length() // VARIABLE_LENGTH_BITS))


def _fits_1(length: int, size: int) -> bool:
    if size == 0:
        return length == 0

    if size == 1:
        return length < FROM_REGISTER

    return length < 1 << 8 * size
