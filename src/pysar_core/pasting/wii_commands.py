"""Lower Wii SEQ commands to the DS sound library.

mapped() replaces timed changes with immediate changes and removes unsupported effects. The DS has a fixed timebase
of 48 ticks per beat. Tempo changes compensate for that limit when the resulting timing stays close enough.
"""

from dataclasses import dataclass, field

from pysar_core.pasting.comparing import VOLUMES, Ignored, NoteSetting
from pysar_core.pasting.newer_commands import Mapped
from pysar_core.pasting.rewriting import Replacements, copied, rewritten
from pysar_core.pasting.sequences import Played, performed
from pysar_core.sequence.commands import FULL_VOLUME, Command, Data, Opcode, Random, Simple
from pysar_core.sequence.events import Event, PlayerChange, PlayerParameter
from pysar_core.sequence.events import TrackParameter as Parameter
from pysar_core.sequence.playing import DEFAULT_TIMEBASE

DS_TIMEBASE = DEFAULT_TIMEBASE
DEFAULT_TEMPO = 120


RATES_APART = DS_TIMEBASE // 2


FADES = "volume changes are immediate on DS. Fades are removed"
TIMED: dict[int, tuple[frozenset[Parameter], str]] = {
    Opcode.VOLUME: (frozenset(VOLUMES), FADES),
    Opcode.VOLUME2: (frozenset(VOLUMES), FADES),
    Opcode.PAN: (frozenset({Parameter.PAN}), "pan changes are immediate on DS. Gradual pan movement is removed"),
    Opcode.PITCH_BEND: (
        frozenset({Parameter.PITCH_BEND}),
        "pitch bends are immediate on DS. Gradual bends are removed",
    ),
}


FILTERS = "filter commands are removed because DS has no filters"
EFFECTS = "effect sends are removed because DS has no effects"
UNPLAYED: dict[int, tuple[Parameter, int, str]] = {
    Opcode.LPF_CUTOFF: (Parameter.LPF_CUTOFF, 64, FILTERS),
    Opcode.BIQUAD_TYPE: (Parameter.BIQUAD_TYPE, 0, FILTERS),
    Opcode.BIQUAD_VALUE: (Parameter.BIQUAD_VALUE, 0, FILTERS),
    Opcode.SURROUND_PAN: (
        Parameter.SURROUND_PAN,
        0,
        "surround pan is removed on DS. Sounds play through the front channels",
    ),
    Opcode.FXSEND_A: (Parameter.FX_SEND_A, 0, EFFECTS),
    Opcode.FXSEND_B: (Parameter.FX_SEND_B, 0, EFFECTS),
    Opcode.FXSEND_C: (Parameter.FX_SEND_C, 0, EFFECTS),
}


FULL_MAIN_SEND = FULL_VOLUME
NO_HOLD = 0

ROUNDED_TEMPOS = f"tempos are rounded for the DS clock of {DS_TIMEBASE} ticks per beat"
INITIAL_PANS = "initial pan becomes track pan on DS. Pan changes also move notes that are still playing"
HOLDS = "envelope hold is removed on DS. Notes decay without a hold stage"


TEMPOS = frozenset({PlayerParameter.TEMPO, PlayerParameter.TIMEBASE})
PANS: Ignored = frozenset({Parameter.PAN, NoteSetting.INITIAL_PAN})
HOLDS_LEFT_OUT: Ignored = frozenset({NoteSetting.HOLD})


@dataclass(slots=True)
class _Changes:
    tempo_factor: float

    pans: bool
    notes: set[str] = field(default_factory=set)
    ignoring: Ignored = frozenset()


def mapped(played: Played) -> Mapped | None:
    """Translate commands to DS equivalents and report accepted losses.

    Return None for reduced main sends or timing that cannot be preserved closely enough.
    Initial pan cannot be translated when the sequence already changes track pan.
    """
    commands, labels = copied(played.code)
    simple = [command for command in commands if isinstance(command, Simple)]
    timebases = {command.argument for command in simple if command.opcode == Opcode.TIMEBASE}
    (timebase, *others) = timebases or {DS_TIMEBASE}
    if others or not isinstance(timebase, int) or timebase <= 0:
        return None

    pans = any(command.opcode == Opcode.PAN for command in simple)
    changes = _Changes(timebase / DS_TIMEBASE, pans)
    replacements: Replacements = {}
    for index, command in enumerate(commands):
        if isinstance(command, Simple):
            mapping = _mapped(command, changes)
            if mapping is None:
                return None

            replacements[index] = mapping

    result = rewritten(played, commands, labels, replacements)
    if result is None:
        return None

    if timebases and not _runs_as_fast(result):
        return None

    return Mapped(result, sorted(changes.notes), changes.ignoring)


def _mapped(command: Simple, changes: _Changes) -> list[Command | Data] | None:
    opcode = command.opcode
    time = command.time
    if time is not None:
        command.time = None
        timed = TIMED.get(opcode)
        if timed is not None:
            parameters, outcome = timed
            changes.ignoring |= parameters
            changes.notes.add(outcome)

    if opcode == Opcode.TIMEBASE:
        changes.ignoring |= TEMPOS
        return []

    if opcode == Opcode.TEMPO and changes.tempo_factor != 1:
        return _faster(command, changes)

    if opcode == Opcode.INIT_PAN:
        if changes.pans:
            return None

        changes.ignoring |= PANS
        changes.notes.add(INITIAL_PANS)
        command.opcode = Opcode.PAN
        return [command]

    if opcode == Opcode.ENV_HOLD:
        changes.ignoring |= HOLDS_LEFT_OUT
        if command.argument != NO_HOLD:
            changes.notes.add(HOLDS)

        return []

    if opcode == Opcode.MAINSEND:
        changes.ignoring |= {Parameter.MAIN_SEND}
        return [] if command.argument == FULL_MAIN_SEND else None

    unplayed = UNPLAYED.get(opcode)
    if unplayed is not None:
        parameter, neutral, outcome = unplayed
        changes.ignoring |= {parameter}
        if command.argument != neutral:
            changes.notes.add(outcome)

        return []

    if isinstance(time, Random):
        return _drawing(command)

    return [command]


def _drawing(command: Simple) -> list[Command | Data] | None:
    """Preserve the random draw consumed by a removed time argument."""
    value = command.argument
    if not isinstance(value, int):
        return None

    drawn = Simple(command.opcode, Random(value, value), conditional=command.conditional)
    return [command, drawn]


def _faster(command: Simple, changes: _Changes) -> list[Command | Data] | None:
    tempo = command.argument
    if not isinstance(tempo, int):
        return None

    scaled = tempo * changes.tempo_factor
    if scaled != round(scaled):
        changes.notes.add(ROUNDED_TEMPOS)

    command.argument = round(scaled)
    return [command]


def _runs_as_fast(played: Played) -> bool:
    events = performed(played.code, played.label, played.instruments)
    before, after = _rates(played.events), _rates(events)
    ticks = sorted(before.keys() | after.keys())
    old = new = DEFAULT_TEMPO * DS_TIMEBASE
    for tick in ticks:
        old, new = before.get(tick, old), after.get(tick, new)
        if abs(old - new) > RATES_APART:
            return False

    return True


def _rates(events: list[Event]) -> dict[int, int]:
    """Record ticks per minute at each tempo or timebase change."""
    tempo, timebase = DEFAULT_TEMPO, DS_TIMEBASE
    rates = {}
    for event in events:
        if isinstance(event, PlayerChange):
            if event.parameter is PlayerParameter.TEMPO:
                tempo = event.value
            elif event.parameter is PlayerParameter.TIMEBASE:
                timebase = event.value

            rates[event.tick] = tempo * timebase

    return rates
