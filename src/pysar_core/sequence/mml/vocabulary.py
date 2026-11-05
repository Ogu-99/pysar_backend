"""Describe SEQ MML commands for editor completion.

vocabulary() reports the words and argument shapes supported by a dialect. The same opcode names are used by parsing
and writing. This metadata does not validate a complete source line.
"""

from collections.abc import Mapping
from dataclasses import dataclass

from pysar_core.sequence.commands import U8_OPCODES, U16_EX_OPCODES, VARIABLE_EX_OPCODES, ExOpcode, encoding_of
from pysar_core.sequence.dialect import Dialect
from pysar_core.sequence.mml import names
from pysar_core.sequence.mml.names import ALIASES, CONSTANTS, NAMES, SWITCH_NAMES

CONDITIONAL = names.CONDITIONAL_SUFFIX
VALUE_SUFFIXES = tuple(names.VALUE_SUFFIXES.values())
TIME_SUFFIXES = tuple(names.TIME_SUFFIXES.values())
SUFFIXES = (CONDITIONAL, *VALUE_SUFFIXES, *TIME_SUFFIXES)

NOTE_ARGUMENTS = ("velocity", "length")
CONTROL_ARGUMENTS = {
    "jump": ("label",),
    "call": ("label",),
    "open_track": ("track", "label"),
    "alloc_track": ("tracks",),
}
VARIABLE_ARGUMENTS = ("variable", "value")
VALUE_ARGUMENT = ("value",)


@dataclass(frozen=True, slots=True)
class Word:
    name: str
    arguments: tuple[str, ...]
    suffixes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Vocabulary:
    commands: tuple[Word, ...]
    note: Word
    aliases: Mapping[str, str]
    constants: Mapping[str, int]


def vocabulary(dialect: Dialect) -> Vocabulary:
    commands = [*_switches(dialect), *_controls(), *_simple_commands(dialect), *_ex_commands(dialect)]
    note = Word("note", NOTE_ARGUMENTS, (CONDITIONAL, *VALUE_SUFFIXES))
    return Vocabulary(tuple(commands), note, dict(ALIASES), dict(CONSTANTS))


def _switches(dialect: Dialect) -> list[Word]:
    return [Word(name, (), (CONDITIONAL,)) for name, (opcode, _) in SWITCH_NAMES.items() if dialect.knows(opcode)]


def _controls() -> list[Word]:
    return [Word(name, arguments, (CONDITIONAL,)) for name, arguments in CONTROL_ARGUMENTS.items()]


def _simple_commands(dialect: Dialect) -> list[Word]:
    words = []
    for opcode, name in NAMES.items():
        if name in CONTROL_ARGUMENTS or not dialect.knows(opcode):
            continue

        if encoding_of(opcode) is None:
            words.append(Word(name, (), (CONDITIONAL,)))
            continue

        takes_time = opcode in U8_OPCODES and dialect.has_times
        times = TIME_SUFFIXES if takes_time else ()
        suffixes = (CONDITIONAL, *VALUE_SUFFIXES, *times)
        words.append(Word(name, VALUE_ARGUMENT, suffixes))

    return words


def _ex_commands(dialect: Dialect) -> list[Word]:
    words = []
    for opcode in ExOpcode:
        if not dialect.knows_ex(opcode):
            continue

        name = opcode.name.lower()
        if opcode in VARIABLE_EX_OPCODES:
            suffixes = (CONDITIONAL, *VALUE_SUFFIXES)
            words.append(Word(name, VARIABLE_ARGUMENTS, suffixes))
        elif opcode in U16_EX_OPCODES:
            suffixes = (CONDITIONAL, *VALUE_SUFFIXES)
            words.append(Word(name, VALUE_ARGUMENT, suffixes))
        elif opcode in dialect.byte_ex_opcodes:
            words.append(Word(name, VALUE_ARGUMENT, (CONDITIONAL,)))
        else:
            words.append(Word(name, (), (CONDITIONAL,)))

    return words
