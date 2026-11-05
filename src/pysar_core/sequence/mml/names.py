"""Map SEQ opcodes and note keys to MML names.

The command reader and writer share these names and suffix tables. note_name() and key_of() convert MIDI key numbers
without changing octave conventions between parsing and formatting.
"""

import re

from pysar_core.sequence.commands import TRACKS, ExOpcode, MuteMode, Opcode, Random, Variable

UNNAMED_OPCODES = {
    Opcode.RANDOM,
    Opcode.VARIABLE,
    Opcode.IF,
    Opcode.TIME,
    Opcode.TIME_RANDOM,
    Opcode.TIME_VARIABLE,
    Opcode.EX_COMMAND,
}
NAMES: dict[int, str] = {opcode: opcode.name.lower() for opcode in Opcode if opcode not in UNNAMED_OPCODES}
EX_NAMES: dict[int, str] = {opcode: opcode.name.lower() for opcode in ExOpcode}
OPCODES = {name: opcode for opcode, name in NAMES.items()}
EX_OPCODES = {name: opcode for opcode, name in EX_NAMES.items()}

CONTROL_NAMES = ("jump", "call", "open_track", "alloc_track")

CONDITIONAL_SUFFIX = "_if"
VALUE_SUFFIXES: dict[type, str] = {Random: "_r", Variable: "_v"}
TIME_SUFFIXES: dict[type, str] = {int: "_t", Random: "_tr", Variable: "_tv"}

ALIASES = {"alloctrack": "alloc_track", "opentrack": "open_track", "notewait": "note_wait"}

SWITCHES: dict[int, tuple[str, str]] = {
    Opcode.MONOPHONIC: ("monophonic_on", "monophonic_off"),
    Opcode.NOTE_WAIT: ("notewait_on", "notewait_off"),
    Opcode.TIE: ("tieon", "tieoff"),
    Opcode.PORTA_SW: ("porta_on", "porta_off"),
    Opcode.DAMPER: ("damper_on", "damper_off"),
}


def _switch_names() -> dict[str, tuple[int, int]]:
    names: dict[str, tuple[int, int]] = {}
    for opcode, (on, off) in SWITCHES.items():
        name = NAMES[opcode]
        names[on] = names[f"{name}_on"] = (opcode, 1)
        names[off] = names[f"{name}_off"] = (opcode, 0)

    return names


SWITCH_NAMES = _switch_names()

CONSTANTS = {
    **{f"TRACK_{track}": 1 << track for track in range(TRACKS)},
    "MOD_TYPE_PITCH": 0,
    "MOD_TYPE_VOLUME": 1,
    "MOD_TYPE_PAN": 2,
    **{f"MUTE_{mode.name}": mode.value for mode in MuteMode},
}

_NOTE_NAMES = ["c", "cs", "d", "ds", "e", "f", "fs", "g", "gs", "a", "as", "b"]
_SEMITONES = {"c": 0, "d": 2, "e": 4, "f": 5, "g": 7, "a": 9, "b": 11}
_KEYS_PER_OCTAVE = 12

_NOTE = re.compile(r"([a-g])([ns#b]?)(-?[0-9]{1,40}|m[0-9]{1,40})?|n([0-9]{1,40})")

_DEFAULT_OCTAVE = 4


def note_name(key: int) -> str:
    octave, semitone = divmod(key, _KEYS_PER_OCTAVE)
    return f"{_NOTE_NAMES[semitone]}{octave - 1}"


def key_of(name: str) -> int | None:
    match = _NOTE.fullmatch(name.lower())
    if match is None:
        return None

    letter, accidental, octave, number = match.groups()
    if number is not None:
        return int(number)

    key = _SEMITONES[letter]
    if accidental in ("s", "#"):
        key += 1
    elif accidental == "b":
        key -= 1

    if octave is None:
        octave_number = _DEFAULT_OCTAVE
    elif octave.startswith("m"):
        octave_number = -int(octave[1:])
    else:
        octave_number = int(octave)

    return (octave_number + 1) * _KEYS_PER_OCTAVE + key
