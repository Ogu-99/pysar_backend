"""Translate SEQ commands between Nintendo sound libraries.

translated() lowers unsupported commands to the target dialect stored in Played.code. It checks the encoded bytecode
and compares the result against the recorded source performance. Accepted approximations are reported as notes.
"""

from dataclasses import dataclass, field

from pysar_core.errors import WriteError
from pysar_core.pasting import lowering, newer_commands, track_variables, volumes, wii_commands
from pysar_core.pasting.comparing import VOLUMES, Ignored, plays_alike
from pysar_core.pasting.sequences import Played
from pysar_core.sequence import bytecode
from pysar_core.sequence.code_flow import is_simple
from pysar_core.sequence.commands import Opcode, Simple

RANDOM_VOLUMES = "random volume ranges are scaled by the other volume controller"


@dataclass(slots=True)
class Translation:
    """Pair translated code with notes about audible approximations."""

    played: Played

    notes: list[str] = field(default_factory=list)


def translated(played: Played) -> Translation | None:
    """Translate commands to the dialect of played.code.

    played.events must describe the source performance. The source commands are left unchanged.
    Return None if the target cannot encode the result or the performance differs beyond reported approximations.
    """
    dialect = played.code.dialect
    translation = Translation(played)
    ignoring: Ignored = frozenset()
    if not dialect.picks_banks and _has(played, Opcode.BANK_SELECT):
        lowered = lowering.lowered(played)
        if lowered is None:
            return None

        translation.played = lowered

    if not dialect.timed_volumes and _times_volume2(translation.played):
        folded = volumes.folded(translation.played)
        if folded is None:
            return None

        translation.played = folded.played
        if folded.close:
            translation.notes.append(RANDOM_VOLUMES)
            ignoring |= frozenset(VOLUMES)

    if not dialect.has_extra_lfos:
        mapped = newer_commands.mapped(translation.played)
        if mapped is None:
            return None

        translation.played = mapped.played
        translation.notes += mapped.notes
        ignoring |= mapped.ignoring

    if not dialect.has_times:
        mapped = wii_commands.mapped(translation.played)
        if mapped is None:
            return None

        translation.played = mapped.played
        translation.notes += mapped.notes
        ignoring |= mapped.ignoring

    if not dialect.track_variables:
        renamed = track_variables.sequence_variables(translation.played)
        if renamed is None:
            return None

        translation.played = renamed

    if not _storable(translation.played):
        return None

    return translation if plays_alike(translation.played, ignoring) else None


def _storable(played: Played) -> bool:
    try:
        bytecode.encode(played.code)
    except WriteError:
        return False

    return True


def _has(played: Played, opcode: int) -> bool:
    return any(is_simple(command, opcode) for command in played.code.commands)


def _times_volume2(played: Played) -> bool:
    return any(
        isinstance(command, Simple) and command.opcode == Opcode.VOLUME2 and command.time is not None
        for command in played.code.commands
    )
