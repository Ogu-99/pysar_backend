"""Lower newer Nintendo SEQ commands to Wii-compatible commands.

mapped() translates LFO settings and timed main volume changes. It retains one LFO index across the sequence.
The result reports approximations and identifies settings that the final performance comparison must ignore.
"""

from dataclasses import dataclass, field

from pysar_core.pasting.comparing import FIRST_LFO, Ignored
from pysar_core.pasting.rewriting import Replacements, copied, rewritten
from pysar_core.pasting.sequences import Played
from pysar_core.sequence.commands import Argument, Command, Data, ExCommand, ExOpcode, Opcode, Simple
from pysar_core.sequence.events import PlayerParameter, TrackParameter

LFO_SETTINGS = ("CURVE", "PHASE", "DEPTH", "SPEED", "TYPE", "RANGE", "DELAY", "PERIOD")
EXTRA_LFOS = (2, 3, 4)


SETTING_OF = {
    ExOpcode[f"MOD{lfo}_{name}"]: (Opcode[f"MOD_{name}"], lfo - 1) for lfo in EXTRA_LFOS for name in LFO_SETTINGS
}
FIRST_LFO_COMMANDS = frozenset(Opcode[f"MOD_{name}"] for name in LFO_SETTINGS)


# Periods count 10 ms steps. Speeds count 0.390625 Hz steps.
PERIOD_SPEEDS = 256
MAX_SPEED = 255

SINE = 0
NO_PHASE = 0

LFO_PARAMETERS = frozenset(TrackParameter[f"MOD_{name}"] for name in LFO_SETTINGS)
MAIN_VOLUME = frozenset({PlayerParameter.MAIN_VOLUME})


@dataclass(slots=True)
class Mapped:
    """Pair translated code with approximation notes and ignored comparison settings."""

    played: Played

    notes: list[str] = field(default_factory=list)

    ignoring: Ignored = frozenset()


@dataclass(slots=True)
class _Changes:
    platform: str
    notes: set[str] = field(default_factory=set)
    ignoring: Ignored = frozenset()


def mapped(played: Played) -> Mapped | None:
    """Replace newer commands with Wii-compatible equivalents.

    Return None for dynamic LFO periods or replacements that leave broken references.
    """
    commands, labels = copied(played.code)
    working = {lfo for command in commands if (lfo := _working_lfo(command)) is not None}
    kept = min(working, default=None)
    changes = _Changes(played.code.dialect.name)
    if len(working) > 1:
        changes.notes.add(f"only LFO {min(working) + 1} is retained. {changes.platform} supports one LFO per track")

    replacements: Replacements = {}
    for index, command in enumerate(commands):
        mapping = _mapped(command, kept, changes)
        if mapping is None:
            return None

        replacements[index] = mapping

    result = rewritten(played, commands, labels, replacements)
    if result is None:
        return None

    return Mapped(result, sorted(changes.notes), changes.ignoring)


def _working_lfo(command: Command | Data) -> int | None:
    if isinstance(command, Simple) and command.opcode == Opcode.MOD_DEPTH:
        lfo = FIRST_LFO
    elif isinstance(command, ExCommand) and command.opcode in SETTING_OF:
        opcode, lfo = SETTING_OF[ExOpcode(command.opcode)]
        if opcode != Opcode.MOD_DEPTH:
            return None
    else:
        return None

    return None if command.argument == 0 else lfo


def _mapped(command: Command | Data, kept: int | None, changes: _Changes) -> list[Command | Data] | None:
    if _is_lfo(command):
        lfo_command = _on_first_lfo(command, kept)
        if lfo_command is not command:
            changes.ignoring |= LFO_PARAMETERS

        if lfo_command is None:
            return []

        command = lfo_command

    if not isinstance(command, Simple):
        return [command]

    if command.opcode == Opcode.MOD_PERIOD:
        changes.ignoring |= LFO_PARAMETERS
        return _speed_of(command, changes)

    if command.opcode in (Opcode.MOD_CURVE, Opcode.MOD_PHASE):
        changes.ignoring |= LFO_PARAMETERS
        plain = SINE if command.opcode == Opcode.MOD_CURVE else NO_PHASE
        if command.argument != plain:
            changes.notes.add(f"non-sine LFO curves and phase offsets are removed for {changes.platform}")

        return []

    if command.opcode == Opcode.FRONT_BYPASS:
        return []

    if command.opcode == Opcode.MAIN_VOLUME and command.time is not None:
        changes.notes.add(f"main volume changes are immediate on {changes.platform}. Fades are removed")
        changes.ignoring |= MAIN_VOLUME
        command.time = None

    return [command]


def _on_first_lfo(command: Command | Data, kept: int | None) -> Simple | None:
    if isinstance(command, Simple):
        return command if kept in (None, FIRST_LFO) else None

    if not isinstance(command, ExCommand):
        return None

    opcode, lfo = SETTING_OF[ExOpcode(command.opcode)]
    if lfo != kept:
        return None

    argument: Argument | None = command.argument
    return Simple(opcode, argument, conditional=command.conditional)


def _speed_of(command: Simple, changes: _Changes) -> list[Command | Data] | None:
    period = command.argument
    if not isinstance(period, int):
        return None

    speed = 0
    if period > 0:
        speed = min(round(PERIOD_SPEEDS / period), MAX_SPEED)
        if PERIOD_SPEEDS % period:
            changes.notes.add("period-based LFOs use the nearest supported speed")

    command.opcode = Opcode.MOD_SPEED
    command.argument = speed
    return [command]


def _is_lfo(command: Command | Data) -> bool:
    if isinstance(command, ExCommand):
        return command.opcode in SETTING_OF

    return isinstance(command, Simple) and command.opcode in FIRST_LFO_COMMANDS
