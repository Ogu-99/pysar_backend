"""Fold SEQ's second volume controller into its first.

folded() combines both controllers for dialects without timed volume2 commands. Each change needs a known value for the
other controller. Scaling random ranges is approximate and is reported separately from exact folding.
"""

from dataclasses import dataclass

from pysar_core.pasting.rewriting import copied, rewritten
from pysar_core.pasting.sequences import Played
from pysar_core.sequence import code_flow
from pysar_core.sequence.code_flow import Code
from pysar_core.sequence.commands import FULL_VOLUME, Argument, Opcode, Random, Simple

VOLUMES = (Opcode.VOLUME, Opcode.VOLUME2)
START = (FULL_VOLUME, FULL_VOLUME)


@dataclass(slots=True)
class Folded:
    """Pair rewritten code with its volume-conversion accuracy.

    close is True when scaled random ranges only approximate the original draws.
    """

    played: Played

    close: bool = False


def folded(played: Played) -> Folded | None:
    """Combine both volume controllers without changing the source commands.

    Return None when control flow leaves the other volume unknown or a variable cannot be scaled.
    """
    code = Code.of(played.code, VOLUMES, START)
    flow = code_flow.follow(code)
    commands, labels = copied(played.code)
    close = False
    for index, places in flow.after.items():
        command = commands[index]
        if not isinstance(command, Simple):
            return None

        other = len(VOLUMES) - 1 - VOLUMES.index(command.opcode)
        values = {state.values[other] for _, _, state in places}
        if len(values) != 1:
            return None

        (value,) = values
        argument = command.argument
        if value != FULL_VOLUME:
            argument = None if value is None else _product(argument, value)
            close = close or isinstance(argument, Random)

        if argument is None:
            return None

        command.opcode = Opcode.VOLUME
        command.argument = argument

    result = rewritten(played, commands, labels, {})
    return None if result is None else Folded(result, close)


def _product(argument: Argument | None, other: int) -> Argument | None:
    if isinstance(argument, int):
        return round(argument * other / FULL_VOLUME)

    if isinstance(argument, Random):
        lowest = round(argument.minimum * other / FULL_VOLUME)
        return Random(lowest, round(argument.maximum * other / FULL_VOLUME))

    return None
