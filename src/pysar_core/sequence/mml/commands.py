import operator
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.sequence.bytecode import decode_command
from pysar_core.sequence.commands import (
    MAX_KEY,
    U8_OPCODES,
    U16_EX_OPCODES,
    VARIABLE_EX_OPCODES,
    AllocTrack,
    Argument,
    Command,
    Data,
    Encoding,
    ExCommand,
    Jump,
    Note,
    Opcode,
    OpenTrack,
    Random,
    Simple,
    Variable,
    encoding_of,
)
from pysar_core.sequence.dialect import Dialect
from pysar_core.sequence.mml.names import (
    ALIASES,
    CONDITIONAL_SUFFIX,
    CONSTANTS,
    CONTROL_NAMES,
    EX_OPCODES,
    NAMES,
    OPCODES,
    SWITCH_NAMES,
    TIME_SUFFIXES,
    UNNAMED_OPCODES,
    VALUE_SUFFIXES,
    key_of,
)
from pysar_core.sequence.tracks import MAX_VELOCITY


class Mistake(Exception):
    """A mistake on the line being read"""


Read = tuple[Command | Data, str | None]
_Reader = Callable[[str], Read]


@dataclass(frozen=True, slots=True)
class _Suffixes:
    conditional: bool = False
    # "r" or "v" for the value, "t", "tr" or "tv" for the time
    value: str | None = None
    time: str | None = None

_SUFFIXES = {
    suffix: suffix.removeprefix("_")
    for suffix in (
        CONDITIONAL_SUFFIX,
        *VALUE_SUFFIXES.values(),
        *TIME_SUFFIXES.values(),
    )
}


class CommandReader:
    def __init__(self, dialect: Dialect) -> None:
        self.dialect = dialect
        self._readers: dict[str, _Reader] = {}

    def read(self, code: str) -> Read:
        parts = code.split(None, 1)
        word = parts[0]
        reader = self._readers.get(word)
        if reader is None:
            reader = self._readers[word] = _reader_of(word, self.dialect)

        return reader(parts[1] if len(parts) > 1 else "")


def read_command(code: str, dialect: Dialect) -> Read:
    return CommandReader(dialect).read(code)


def _reader_of(word: str, dialect: Dialect) -> _Reader:
    name = word.lower()
    if name in ("raw", ".raw"):
        return lambda rest: (_read_raw(rest, dialect), None)

    try:
        return _command_reader(word, name, dialect)
    except Mistake as mistake:
        return _refusal(str(mistake))


def _refusal(message: str) -> _Reader:
    def refuse(rest: str) -> Read:
        raise Mistake(message)

    return refuse


def _command_reader(word: str, name: str, dialect: Dialect) -> _Reader:
    base, suffixes = _split_suffixes(name)
    base = ALIASES.get(base, base)

    switch = SWITCH_NAMES.get(base)
    if switch is not None:
        opcode, value = switch
        _check_known(word, dialect.knows(opcode), dialect)
        return _switch_reader(word, opcode, value, suffixes)

    key = key_of(base)
    if key is not None:
        return _note_reader(word, key, suffixes)

    if base in CONTROL_NAMES:
        return _control_reader(word, base, suffixes)

    if base in EX_OPCODES:
        opcode = EX_OPCODES[base]
        _check_known(word, dialect.knows_ex(opcode), dialect)
        return _ex_reader(word, opcode, suffixes, dialect)

    found = OPCODES.get(base)
    if found is not None:
        _check_known(word, dialect.knows(found), dialect)
    elif base.startswith("0x"):
        found = _read_opcode(base)
        _check_known(word, dialect.stores(found), dialect)
    else:
        raise Mistake(f"The command {word} is unknown.")

    return _simple_reader(word, found, suffixes, dialect)


def _check_known(word: str, known: bool, dialect: Dialect) -> None:
    if not known:
        raise Mistake(f"{word} isn't a command of the {dialect.name}'s sequences.")


def _split_suffixes(name: str) -> tuple[str, _Suffixes]:
    conditional = False
    value = time = None
    while True:
        suffix = next((s for s in _SUFFIXES if name.endswith(s) and name != s), None)
        if suffix is None:
            return name, _Suffixes(conditional, value, time)

        name = name.removesuffix(suffix)
        kind = _SUFFIXES[suffix]
        if kind == "if":
            if conditional:
                raise Mistake("The suffix _if appears twice.")

            conditional = True
        elif kind in ("r", "v"):
            if value is not None:
                raise Mistake("A command can only have one of _r and _v.")

            value = kind
        else:
            if time is not None:
                raise Mistake("A command can only have one of _t, _tr and _tv.")

            time = kind


def _switch_reader(word: str, opcode: int, value: int, suffixes: _Suffixes) -> _Reader:
    if suffixes.value or suffixes.time:
        raise Mistake(f"{word} takes no arguments.")

    conditional = suffixes.conditional

    def read_switch(rest: str) -> Read:
        if rest:
            raise Mistake(f"{word} takes no arguments.")

        return Simple(opcode, value, conditional=conditional), None

    return read_switch


def _note_reader(word: str, key: int, suffixes: _Suffixes) -> _Reader:
    if not 0 <= key <= MAX_KEY:
        raise Mistake(f"{word} is outside the keys 0 to {MAX_KEY}.")

    if suffixes.time:
        raise Mistake("Notes can't take a time.")

    shape = _Shape(word, suffixes, fixed=1, has_value=True)
    conditional = suffixes.conditional
    plain = suffixes.value is None
    longest = Encoding.VARIABLE_LENGTH.maximum

    def read_note(rest: str) -> Read:
        texts = _texts(rest)
        if plain and len(texts) == 2:
            velocity, ticks = _plain(texts[0]), _plain(texts[1])
            if velocity is not None and ticks is not None and velocity <= MAX_VELOCITY and ticks <= longest:
                return Note(key, velocity, ticks, conditional=conditional), None

        arguments = shape.arguments(texts)
        velocity = arguments.velocity()
        length = arguments.value(Encoding.VARIABLE_LENGTH)
        return Note(key, velocity, length, conditional=conditional), None

    return read_note


def _control_reader(word: str, base: str, suffixes: _Suffixes) -> _Reader:
    if suffixes.value or suffixes.time:
        raise Mistake(f"{word} only takes the suffix _if.")

    conditional = suffixes.conditional
    if base == "alloc_track":
        mask_shape = _Shape(word, suffixes, fixed=1)

        def read_alloc_track(rest: str) -> Read:
            arguments = mask_shape.arguments(_texts(rest))
            return AllocTrack(arguments.track_mask(), conditional=conditional), None

        return read_alloc_track

    if base == "open_track":
        track_shape = _Shape(word, suffixes, fixed=2)

        def read_open_track(rest: str) -> Read:
            arguments = track_shape.arguments(_texts(rest))
            command = OpenTrack(arguments.number(Encoding.U8), conditional=conditional)
            return command, arguments.label()

        return read_open_track

    opcode = Opcode.CALL if base == "call" else Opcode.JUMP
    jump_shape = _Shape(word, suffixes, fixed=1)

    def read_jump(rest: str) -> Read:
        arguments = jump_shape.arguments(_texts(rest))
        return Jump(opcode, conditional=conditional), arguments.label()

    return read_jump


def _ex_reader(word: str, opcode: int, suffixes: _Suffixes, dialect: Dialect) -> _Reader:
    if suffixes.time:
        raise Mistake(f"{word} can't take a time.")

    conditional = suffixes.conditional
    if opcode in VARIABLE_EX_OPCODES:
        variable_shape = _Shape(word, suffixes, fixed=1, has_value=True)

        def read_variable(rest: str) -> Read:
            arguments = variable_shape.arguments(_texts(rest))
            variable = arguments.number(Encoding.U8)
            value = arguments.value(Encoding.S16)
            return ExCommand(opcode, variable, value, conditional=conditional), None

        return read_variable

    if opcode in U16_EX_OPCODES:
        value_shape = _Shape(word, suffixes, has_value=True)

        def read_value(rest: str) -> Read:
            value = value_shape.arguments(_texts(rest)).value(Encoding.U16)
            return ExCommand(opcode, argument=value, conditional=conditional), None

        return read_value

    if opcode in dialect.byte_ex_opcodes:
        byte_shape = _Shape(word, suffixes, fixed=1)

        def read_byte(rest: str) -> Read:
            byte = byte_shape.arguments(_texts(rest)).number(Encoding.U8)
            return ExCommand(opcode, argument=byte, conditional=conditional), None

        return read_byte

    shape = _Shape(word, suffixes)

    def read_bare(rest: str) -> Read:
        shape.arguments(_texts(rest))
        return ExCommand(opcode, conditional=conditional), None

    return read_bare


def _simple_reader(word: str, opcode: int, suffixes: _Suffixes, dialect: Dialect) -> _Reader:
    encoding = encoding_of(opcode)
    takes_time = opcode in U8_OPCODES and dialect.has_times
    if suffixes.time and not takes_time:
        raise Mistake(f"{word} can't take a time.")

    conditional = suffixes.conditional
    shape = _Shape(word, suffixes, has_value=encoding is not None)
    if encoding is None:

        def read_bare(rest: str) -> Read:
            shape.arguments(_texts(rest))
            return Simple(opcode, conditional=conditional), None

        return read_bare

    # Unqualified commands accept random ranges or timed values when the
    # argument count identifies the form unambiguously.
    plain = not suffixes.value and not suffixes.time
    implicit_shapes: dict[int, _Shape] = {}
    if plain and encoding is Encoding.VARIABLE_LENGTH:
        implicit_shapes[2] = _Shape(
            word, _Suffixes(conditional, value="r"), has_value=True
        )
    elif plain and takes_time:
        implicit_shapes[2] = _Shape(
            word, _Suffixes(conditional, time="t"), has_value=True
        )
        implicit_shapes[3] = _Shape(
            word, _Suffixes(conditional, time="tr"), has_value=True
        )

    lowest, highest = encoding.minimum, encoding.maximum

    def read_value(rest: str) -> Read:
        texts = _texts(rest)
        if plain and len(texts) == 1:
            value = _plain(texts[0])
            if value is not None and lowest <= value <= highest:
                return Simple(opcode, value, conditional=conditional), None

        arguments = implicit_shapes.get(len(texts), shape).arguments(texts)
        value_or_source = arguments.value(encoding)
        time = arguments.time()
        return Simple(opcode, value_or_source, time, conditional=conditional), None

    return read_value


def _read_opcode(text: str) -> int:
    try:
        opcode = int(text, 16)
    except ValueError:
        raise Mistake(f"The command {text} is unknown.") from None

    if opcode <= MAX_KEY or opcode in UNNAMED_OPCODES or opcode > 0xFF:
        raise Mistake(f"{text} isn't the opcode of a command with one argument.")

    if NAMES.get(opcode) in CONTROL_NAMES:
        raise Mistake(f"Write {NAMES[opcode]} instead of {text}.")

    return opcode


def _read_raw(text: str, dialect: Dialect) -> Command | Data:
    digits = re.sub(r"\s", "", text).removeprefix("0x").removeprefix("0X")
    try:
        data = bytes.fromhex(digits)
    except ValueError:
        raise Mistake("raw takes an even number of hexadecimal digits.") from None

    if not data:
        raise Mistake("raw needs at least one byte.")

    try:
        command, end = decode_command(data, 0, dialect)
    except (FormatError, UnsupportedError):
        return Data(data)

    # A jump needs a label to point at which raw bytes don't have
    if end != len(data) or isinstance(command, Jump | OpenTrack):
        return Data(data)

    return command


def _texts(rest: str) -> list[str]:
    return [text.strip() for text in rest.split(",")] if rest else []


def _plain(text: str) -> int | None:
    if text.isdigit() and text.isascii() and len(text) <= MAX_NUMBER_LENGTH:
        return int(text)

    return None


def _number(text: str) -> int:
    number = _plain(text)
    if number is None:
        number = key_of(text)

    if number is None:
        number = _Expression(text).evaluate()

    return number


class _Shape:
    __slots__ = ("expected", "suffixes", "word")

    def __init__(
        self,
        word: str,
        suffixes: _Suffixes,
        *,
        fixed: int = 0,
        has_value: bool = False,
    ) -> None:
        if suffixes.value and not has_value:
            raise Mistake(f"{word} has no value that _r or _v could replace.")

        expected = fixed
        if has_value:
            expected += {"r": 2, "v": 1, None: 1}[suffixes.value]

        expected += {"t": 1, "tr": 2, "tv": 1, None: 0}[suffixes.time]
        self.word = word
        self.suffixes = suffixes
        self.expected = expected

    def arguments(self, texts: list[str]) -> "_Arguments":
        expected = self.expected
        if len(texts) != expected:
            noun = "argument" if expected == 1 else "arguments"
            raise Mistake(f"{self.word} takes {expected} {noun}, not {len(texts)}.")

        return _Arguments(texts, self.suffixes)


class _Arguments:
    __slots__ = ("position", "suffixes", "texts")

    def __init__(self, texts: list[str], suffixes: _Suffixes) -> None:
        self.texts = texts
        self.suffixes = suffixes
        # The place of the text to take next
        self.position = 0

    def _take(self) -> tuple[str, int]:
        text = self.texts[self.position]
        self.position += 1
        return text, _number(text)

    def number(self, encoding: Encoding) -> int:
        text, number = self._take()
        if not encoding.minimum <= number <= encoding.maximum:
            low, high = encoding.minimum, encoding.maximum
            raise Mistake(f"{text} is outside the range {low} to {high}.")

        return number

    def velocity(self) -> int:
        # Bytecode allows velocities above 127, but bank ranges end there.
        # Larger stored velocities round-trip through raw bytes.
        text, velocity = self._take()
        if not 0 <= velocity <= MAX_VELOCITY:
            raise Mistake(f"{text} is outside the velocities 0 to {MAX_VELOCITY}.")

        return velocity

    def value(self, encoding: Encoding) -> Argument:
        if self.suffixes.value == "r":
            return Random(self.number(Encoding.S16), self.number(Encoding.S16))

        if self.suffixes.value == "v":
            return Variable(self.number(Encoding.U8))

        return self.number(encoding)

    def time(self) -> Argument | None:
        if self.suffixes.time == "t":
            return self.number(Encoding.S16)

        if self.suffixes.time == "tr":
            return Random(self.number(Encoding.S16), self.number(Encoding.S16))

        if self.suffixes.time == "tv":
            return Variable(self.number(Encoding.U8))

        return None

    def track_mask(self) -> int:
        # Pysar writes the mask in binary, without 0b
        text = self.texts[self.position].replace(" ", "")
        if text and set(text) <= {"0", "1"}:
            digits = text.lstrip("0")
            if len(digits) > 16:
                raise Mistake("The track mask is outside the range 0 to 65535.")

            self.position += 1
            return int(digits, 2) if digits else 0

        return self.number(Encoding.U16)

    def label(self) -> str:
        text = self.texts[self.position]
        self.position += 1
        return text


#
# Expressions
#

_TOKEN = re.compile(
    r"\s*(?:(?P<number>0[xX][0-9a-fA-F]+|0[bB][01]+|\d+)"
    r"|(?P<name>[A-Za-z_]\w*)"
    r"|(?P<operator><<|>>|//|[-+*/%&|^~()]))",
    re.ASCII,
)

MAX_NUMBER_LENGTH = 40
MAX_DEPTH = 64
MAX_SHIFT = 64
MAX_MAGNITUDE = 1 << 64
MAX_SHOWN = 40

_BINARY = {
    "|": (1, operator.or_),
    "^": (2, operator.xor),
    "&": (3, operator.and_),
    "<<": (4, operator.lshift),
    ">>": (4, operator.rshift),
    "+": (5, operator.add),
    "-": (5, operator.sub),
    "*": (6, operator.mul),
    "/": (6, operator.floordiv),
    "//": (6, operator.floordiv),
    "%": (6, operator.mod),
}
_UNARY: dict[str, Callable[[int], int]] = {
    "-": operator.neg,
    "+": operator.pos,
    "~": operator.invert,
}


def evaluate(text: str, constants: Mapping[str, int]) -> int:
    return _Expression(text, constants).evaluate()


class _Expression:
    def __init__(self, text: str, constants: Mapping[str, int] = CONSTANTS) -> None:
        self.constants = constants
        self.text = text if len(text) <= MAX_SHOWN else f"{text[:MAX_SHOWN]}..."
        self.tokens: list[tuple[str, str]] = []
        position = 0
        end = len(text.rstrip())
        while position < end:
            match = _TOKEN.match(text, position)
            if match is None:
                raise Mistake(f"{self.text} isn't a number.")

            kind = match.lastgroup or ""
            self.tokens.append((kind, match.group(kind)))
            position = match.end()

        self.position = 0
        self.depth = 0

    def evaluate(self) -> int:
        if not self.tokens:
            raise Mistake("An argument is empty.")

        value = self._binary(1)
        if self.position < len(self.tokens):
            raise Mistake(f"{self.text} isn't a number.")

        return value

    def _binary(self, lowest: int) -> int:
        left = self._unary()
        while (token := self._peek()) in _BINARY and _BINARY[token][0] >= lowest:
            self.position += 1
            precedence, apply = _BINARY[token]
            right = self._binary(precedence + 1)
            if token in ("<<", ">>") and right > MAX_SHIFT:
                raise Mistake(f"{self.text} shifts too far.")

            try:
                left = apply(left, right)
            except (ZeroDivisionError, ValueError):
                raise Mistake(f"{self.text} can't be calculated.") from None

            if abs(left) > MAX_MAGNITUDE:
                raise Mistake(f"{self.text} is too large.")

        return left

    def _unary(self) -> int:
        kind, token = self._next()
        if token in _UNARY or token == "(":
            self.depth += 1
            if self.depth > MAX_DEPTH:
                raise Mistake(f"{self.text} nests too deeply.")

            value = self._nested(token)
            self.depth -= 1
            return value

        if kind == "number":
            if len(token) > MAX_NUMBER_LENGTH:
                raise Mistake(f"{self.text} is too large.")

            prefixed = token[:2].lower() in ("0x", "0b")
            return int(token, 0) if prefixed else int(token)

        if kind == "name" and token in self.constants:
            return self.constants[token]

        raise Mistake(f"{self.text} isn't a number.")

    def _nested(self, token: str) -> int:
        if token in _UNARY:
            return _UNARY[token](self._unary())

        value = self._binary(1)
        if self._next()[1] != ")":
            raise Mistake(f"{self.text} is missing a ).")

        return value

    def _peek(self) -> str | None:
        if self.position < len(self.tokens):
            return self.tokens[self.position][1]

        return None

    def _next(self) -> tuple[str, str]:
        if self.position >= len(self.tokens):
            raise Mistake(f"{self.text} ends too early.")

        token = self.tokens[self.position]
        self.position += 1
        return token
