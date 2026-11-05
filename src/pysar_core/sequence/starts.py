"""Resolve SEQ entry points and initial game variables.

start_of() resolves a label or command into its command index and allocated-track mask. Initial alloctrack commands are
consumed before playback. initial_variables() validates supplied variable numbers and applies signed 16-bit wrapping.
"""

from collections.abc import Mapping

from pysar_core.sequence.bytecode import Sequence
from pysar_core.sequence.commands import FIRST_TRACK, AllocTrack, Command, Data
from pysar_core.sequence.variables import LOCAL_AND_GLOBAL_VARIABLES, VARIABLE_DEFAULT, s16


def start_of(
    sequence: Sequence, start: str | Command, tracks: int | None, positions: Mapping[Command | Data, int]
) -> tuple[int, int]:
    if isinstance(start, str):
        start, label_tracks = _label_start(sequence, start, positions)
        tracks = label_tracks if tracks is None else tracks

    if start not in positions:
        raise ValueError("entry-point command is absent from the sequence")

    tracks = FIRST_TRACK if tracks is None else tracks
    if not tracks & FIRST_TRACK:
        raise ValueError(f"track mask {tracks:#x} must include track zero")

    return positions[start], tracks


def initial_variables(given: Mapping[int, int]) -> list[int]:
    variables = [VARIABLE_DEFAULT] * LOCAL_AND_GLOBAL_VARIABLES.stop
    for number, value in given.items():
        if number not in LOCAL_AND_GLOBAL_VARIABLES:
            raise ValueError(f"initial variable number must be 0..31, got {number!r}")

        variables[number] = s16(value)

    return variables


def _label_start(sequence: Sequence, label: str, positions: Mapping[Command | Data, int]) -> tuple[Command, int]:
    if label not in sequence.labels:
        raise ValueError(f"sequence has no label {label!r}")

    start = sequence.labels[label]
    if not isinstance(start, AllocTrack) or start.conditional:
        return start, FIRST_TRACK

    # Initial alloctrack reserves tracks before execution starts.
    if start not in positions:
        raise ValueError("entry-point command is absent from the sequence")

    place = positions[start] + 1
    following = sequence.commands[place] if place < len(sequence.commands) else None
    if not isinstance(following, Command):
        raise ValueError(f"label {label!r} has no command after alloctrack")

    return following, start.tracks | FIRST_TRACK
