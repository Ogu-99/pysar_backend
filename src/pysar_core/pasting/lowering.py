"""Merge SEQ bank selections into a single bank.

lowered() rewrites bank and program commands for targets such as Wii and DS. Programs from the first bank keep their
numbers. Other programs follow them. Shared track code is copied when its bank selections need different replacements.
"""

from collections.abc import Callable
from dataclasses import dataclass, replace

from pysar_core.codec.audio import Audio
from pysar_core.pasting.rewriting import Replacements, copied, rewritten
from pysar_core.pasting.sequences import FIRST_BANK, Played
from pysar_core.pasting.untangling import untangled
from pysar_core.rendering.instruments import Instruments
from pysar_core.sequence import code_flow
from pysar_core.sequence.code_flow import Code, Flow, State, Use, is_simple
from pysar_core.sequence.commands import (
    Argument,
    Command,
    Data,
    ExCommand,
    ExOpcode,
    Jump,
    Opcode,
    OpenTrack,
    Random,
    Simple,
    Variable,
)
from pysar_core.sequence.events import Event, NoteOn
from pysar_core.sounds import Instrument
from pysar_core.sounds import banks as sound_banks
from pysar_core.sounds.programs import with_instruments
from pysar_core.sounds.waves import DecodedWaves

PICKING = (Opcode.BANK_SELECT, Opcode.PRG)
BANK, PROGRAM = range(len(PICKING))

FIRST_PROGRAM = 0
START = (FIRST_BANK, FIRST_PROGRAM)
MAX_VARIABLE_PROGRAM = 0x7FFF


@dataclass(slots=True)
class _Merging:
    """Map source bank and program pairs to a single destination bank."""

    numbers: dict[tuple[int, int], int]

    offsets: dict[int, int]


@dataclass(frozen=True, slots=True)
class _Pick:
    """Describe a replacement program argument and any temporary variable offset."""

    argument: Argument

    offset: int = 0


def lowered(played: Played) -> Played | None:
    """Replace bank selections with programs from one merged bank.

    Return None when control flow prevents a safe rewrite. Source commands and banks are left unchanged.
    Variable programs need a literal assignment in the same uninterrupted block.
    """
    commands = played.code.commands
    if not any(is_simple(command, Opcode.BANK_SELECT) for command in commands):
        return None

    result = _merged(played)
    if result is not None:
        return result

    tracks_apart = untangled(played)
    return None if tracks_apart is None else _merged(tracks_apart)


def _merged(played: Played) -> Played | None:
    code = Code.of(played.code, PICKING, START)
    flow = code_flow.follow(code)
    merging = _merging(played, flow)
    if not _safe_program_variables(code, flow, merging, played.instruments):
        return None

    picks = _picks(code, flow, merging)
    if picks is None:
        return None

    commands, labels = copied(played.code)
    replacements: Replacements = {
        index: _replacement(command, picks.get(index))
        for index, command in enumerate(commands)
        if is_simple(command, *PICKING)
    }
    result = rewritten(played, commands, labels, replacements)
    if result is None:
        return None

    bank = _merged_bank(played.instruments, merging.numbers)
    events = [_merged_note(event, merging.numbers) for event in result.events]
    return Played(result.code, played.label, [Instruments(bank)], events)


def _safe_program_variables(code: Code, flow: Flow, merging: _Merging, instruments: list[Instruments | None]) -> bool:
    entries = set(code.starts)
    entries |= {
        code.positions[command.target]
        for command in code.commands
        if isinstance(command, Jump | OpenTrack) and command.target is not None
    }
    for index, places in flow.after.items():
        command = code.commands[index]
        if not is_simple(command, Opcode.PRG) or not isinstance(command, Simple):
            continue

        argument = command.argument
        if not isinstance(argument, Variable):
            continue

        value = _assigned_program(code, index, argument.number, entries)
        if value is None:
            return False

        for _, _, state in places:
            bank = state.values[BANK]
            offset = None if bank is None else merging.offsets.get(bank)
            if bank is None or offset is None:
                return False

            source = instruments[bank] if 0 <= bank < len(instruments) else None
            count = len(source.bank.programs) if source is not None else 0
            if not -1 <= value < count or offset > MAX_VARIABLE_PROGRAM:
                return False

            if not -1 <= value + offset <= MAX_VARIABLE_PROGRAM:
                return False

    return True


def _assigned_program(code: Code, index: int, variable: int, entries: set[int]) -> int | None:
    """Read a literal assignment in the same uninterrupted block as the program command."""
    while index > 0 and index not in entries:
        index -= 1
        command = code.commands[index]
        if isinstance(command, ExCommand):
            if command.opcode == ExOpcode.SETVAR and command.variable == variable and not command.conditional:
                return command.argument if isinstance(command.argument, int) else None

            return None

        # Other commands can yield or change control flow before the variable is read.
        if not is_simple(command, *PICKING):
            return None

    return None


def _picks(code: Code, flow: Flow, merging: _Merging) -> dict[int, _Pick | None] | None:
    dropped: set[int] = set()
    while True:
        picking = set(flow.after) - dropped
        uses = {index: code_flow.uses(code, picking, flow.after[index]) for index in picking}
        picks = {index: _pick(code.commands[index], uses[index], merging) for index in picking}
        conflicts = {index for index in picking if uses[index] and picks[index] is None}
        if not conflicts:
            return picks if _starts_alike(code, flow, picking, merging) else None

        commands = [code.commands[index] for index in conflicts]
        if not all(is_simple(command, Opcode.BANK_SELECT) for command in commands):
            return None

        dropped |= conflicts


def _starts_alike(code: Code, flow: Flow, picking: set[int], merging: _Merging) -> bool:
    for position, state in flow.starts:
        uses = code_flow.uses(code, picking, [(position, (), state)])
        if not all(_same_program(first, use, merging) for first, use in uses):
            return False

    return True


def _pick(command: Command | Data, uses: set[Use], merging: _Merging) -> _Pick | None:
    if not isinstance(command, Simple):
        return None

    pairs = {use.known() for _, use in uses}
    picked = {merging.numbers.get(_pair(pair)) for pair in pairs if pair is not None}
    if None not in pairs and len(picked) == 1:
        number = picked.pop()
        return None if number is None else _Pick(number)

    unchanged = all(use.values == first.values for first, use in uses)
    banks = {use.values[BANK] for _, use in uses}
    if command.opcode != Opcode.PRG or not unchanged or len(banks) != 1:
        return None

    bank = banks.pop()
    offset = None if bank is None else merging.offsets.get(bank)
    return None if offset is None else _shifted(command.argument, offset)


def _shifted(argument: Argument | None, offset: int) -> _Pick | None:
    if isinstance(argument, Random):
        moved = Random(argument.minimum + offset, argument.maximum + offset)
        return _Pick(moved)

    if isinstance(argument, Variable):
        return _Pick(argument, offset)

    return None


def _same_program(first: State, use: State, merging: _Merging) -> bool:
    if first.values == use.values:
        return True

    before, after = first.known(), use.known()
    if before is None or after is None:
        return False

    return merging.numbers.get(_pair(before)) == merging.numbers.get(_pair(after))


def _replacement(command: Command | Data, pick: _Pick | None) -> list[Command | Data]:
    if pick is None or not isinstance(command, Simple):
        return []

    command.opcode = Opcode.PRG
    command.argument = pick.argument
    command.time = None
    if not pick.offset or not isinstance(pick.argument, Variable):
        return [command]

    number = pick.argument.number
    added = ExCommand(ExOpcode.ADDVAR, number, pick.offset)
    taken = ExCommand(ExOpcode.SUBVAR, number, pick.offset)
    return [added, command, taken]


def _merging(played: Played, flow: Flow) -> _Merging:
    """Keep the first bank in place and append other programs or contiguous bank ranges."""
    states = _states(played, flow)
    pairs = {_pair(known) for state in states if (known := state.known())}
    whole = _whole_banks(played, flow)
    sizes = _sizes(played, pairs)
    free = sizes.get(FIRST_BANK, 0)
    first = {(FIRST_BANK, program): program for program in range(free)}
    merging = _Merging(first, {FIRST_BANK: 0})
    for bank in sorted(({bank for bank, _ in pairs} | whole.keys()) - {FIRST_BANK}):
        programs = [program for each, program in sorted(pairs) if each == bank]
        if bank in whole:
            # Negative program choices must stay silent after the bank is moved past other programs.
            free += whole[bank]

            merging.offsets[bank] = free
            programs = list(range(sizes[bank]))

        for number, program in enumerate(programs, free):
            merging.numbers[bank, program] = number

        free += len(programs)

    return merging


def _whole_banks(played: Played, flow: Flow) -> dict[int, int]:
    """Find banks needing contiguous ranges and count their leading silent slots."""
    whole: dict[int, int] = {}
    for index, places in flow.after.items():
        command = played.code.commands[index]
        if not is_simple(command, Opcode.PRG) or not isinstance(command, Simple):
            continue

        argument = command.argument
        if isinstance(argument, int):
            continue

        # Variables default to -1. Random commands expose their full range without running the code.
        padding = -min(argument.minimum, argument.maximum, 0) if isinstance(argument, Random) else 1
        for _, _, state in places:
            bank = state.values[BANK]
            if bank is not None:
                whole[bank] = max(whole.get(bank, 0), padding)

    return whole


def _states(played: Played, flow: Flow) -> set[State]:
    states = {state for _, state in flow.starts}
    for places in flow.after.values():
        states |= {state for _, _, state in places}

    notes = [event for event in played.events if isinstance(event, NoteOn)]
    return states | {State((note.bank, note.program)) for note in notes}


def _sizes(played: Played, pairs: set[tuple[int, int]]) -> dict[int, int]:
    ranges = [
        command.argument
        for command in played.code.commands
        if is_simple(command, Opcode.PRG) and isinstance(command, Simple) and isinstance(command.argument, Random)
    ]
    reach = max((max(each.minimum, each.maximum) + 1 for each in ranges), default=0)
    sizes: dict[int, int] = {}
    for bank, instruments in enumerate(played.instruments):
        own = len(instruments.bank.programs) if instruments is not None else 0
        sizes[bank] = max(own, reach)

    for bank, program in pairs:
        sizes[bank] = max(sizes.get(bank, 0), program + 1)

    return sizes


def _pair(values: tuple[int, ...]) -> tuple[int, int]:
    return values[BANK], values[PROGRAM]


def _merged_bank(instruments: list[Instruments | None], numbers: dict[tuple[int, int], int]) -> sound_banks.Bank:
    size = max(numbers.values()) + 1 if numbers else 0
    programs: list[sound_banks.Program | None] = [None] * size
    waves: dict[tuple[int, int], int] = {}
    audio: list[Audio] = []
    for (bank, program), number in numbers.items():
        found = instruments[bank] if bank < len(instruments) else None
        own = found.bank.programs if found is not None else []
        played = own[program] if program < len(own) else None
        if found is not None and played is not None:
            moved = _moving(found, bank, waves, audio)
            programs[number] = with_instruments(played, moved)

    return sound_banks.Bank(programs, DecodedWaves(audio))


def _moving(
    found: Instruments, bank: int, waves: dict[tuple[int, int], int], audio: list[Audio]
) -> Callable[[Instrument], Instrument]:

    def moved(instrument: Instrument) -> Instrument:
        key = bank, instrument.wave
        if key not in waves:
            waves[key] = len(audio)
            audio.append(found.wave(instrument.wave))

        return replace(instrument, wave=waves[key])

    return moved


def _merged_note(event: Event, numbers: dict[tuple[int, int], int]) -> Event:
    if not isinstance(event, NoteOn):
        return event

    program = numbers.get((event.bank, event.program), event.program)
    return replace(event, bank=FIRST_BANK, program=program)
