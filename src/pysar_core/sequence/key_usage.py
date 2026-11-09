"""Find the keys SEQ code plays with each instrument program, without playing it.

key_usage() walks every track from an entry point through its calls, loops, conditions and opened tracks.
It keeps the bank, program, transpose and velocity range each note command sees. The result counts note commands per
bank slot, program and played key with the velocities they reach.

The walk also keeps the variables these settings read, as far as the sequence assigns them. Random values become
every value of their range up to MAX_CANDIDATES. Variables the game sets, larger ranges and values the walk loses track
of are unknown. A note with an unknown program or bank is left out. One with an unknown key counts its program
without keys. KeyUsage keeps apart which banks and programs these notes leave incomplete. An unknown velocity range
counts the note at every velocity up to its own.

Opened tracks start with the opener's local and global variables. A track reading a local or global variable can also
see any value another track of the sound writes to it. The walk repeats until it finds no new such value. It takes
other sounds and the game to leave the variables a sound writes alone.

A track opened again keeps its settings and track variables, since open_track doesn't reset them. A track the walk
opens more than once can start with any state it had before, as the walk before found them.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field, replace

from pysar_core.sequence import code_flow, levels
from pysar_core.sequence.bytecode import Sequence
from pysar_core.sequence.code_flow import Code, Place, State
from pysar_core.sequence.commands import (
    COMPARING_EX_OPCODES,
    MAX_KEY,
    TRACKS,
    Argument,
    Command,
    Data,
    Encoding,
    ExCommand,
    ExOpcode,
    Note,
    Opcode,
    OpenTrack,
    Random,
    Simple,
    Variable,
    encoding_of,
)
from pysar_core.sequence.dialect import Dialect
from pysar_core.sequence.interpreter import MAX_PROGRAM
from pysar_core.sequence.tracks import MAX_VELOCITY
from pysar_core.sequence.variables import (
    COMPARISONS,
    LOCAL_AND_GLOBAL_VARIABLES,
    OPERATIONS,
    TRACK_VARIABLES,
    VARIABLE_DEFAULT,
    calculate,
    cast,
    s16,
)

MAX_CANDIDATES = 128
# Visited places per entry point and its tracks. Code with more states than this is reported incomplete.
MAX_VISITS = 200_000
# Distinct states of a place before the walk forgets its variables there
MAX_STATES = 64

FIRST_TRACK = 0

_SETTING = (Opcode.PRG, Opcode.TRANSPOSE, Opcode.VELOCITY_RANGE)
_PICKING_SETTING = (*_SETTING, Opcode.BANK_SELECT)
_START = (0, 0, MAX_VELOCITY)
_PICKING_START = (*_START, 0)
_PROGRAM, _TRANSPOSE, _VELOCITY_RANGE, _BANK = range(len(_PICKING_SETTING))

Slot = tuple[int, int]
_Visit = tuple[int, int, code_flow.Stack, State]
# Values tracks write to local and global variables, by variable and track
_Written = dict[tuple[int, int], set[int | None]]
# The values of tracks opened more than once, by track. The opener's local and global variables replace theirs.
_Reopened = dict[int, set[tuple[int | None, ...]]]
# Walks that collect the variables tracks write for others. Variables still changing after them are unknown.
ROUNDS = 4


@dataclass(slots=True)
class KeyUse:
    """How a key is played: velocity range and number of note commands."""

    lowest: int
    highest: int
    notes: int = 0


@dataclass(slots=True)
class KeyUsage:
    """Keys played per (bank slot, program), each key with its KeyUse.

    Attributes:
        unknown: Bank slots that play notes whose program isn't known. None stands for notes whose bank slot isn't
            known, which can play any slot.
        unknown_keys: Programs that play notes whose keys aren't known. They may have no keys.
        partial: The walk gave up before it followed all the code. Notes of any slot and program may be missing.
    """

    programs: dict[Slot, dict[int, KeyUse]] = field(default_factory=dict)
    unknown: set[int | None] = field(default_factory=set)
    unknown_keys: set[Slot] = field(default_factory=set)
    partial: bool = False

    @property
    def complete(self) -> bool:
        return not self.unknown and not self.unknown_keys and not self.partial

    def add_unknown_key(self, slot: int, program: int) -> None:
        self.programs.setdefault((slot, program), {})
        self.unknown_keys.add((slot, program))

    def add(self, slot: int, program: int, key: int, lowest: int, highest: int, notes: int = 1) -> None:
        keys = self.programs.setdefault((slot, program), {})
        use = keys.get(key)
        if use is None:
            keys[key] = KeyUse(lowest, highest, notes)
            return

        use.lowest = min(use.lowest, lowest)
        use.highest = max(use.highest, highest)
        use.notes += notes


def key_usage(sequence: Sequence, start: Command, positions: dict[Command | Data, int] | None = None) -> KeyUsage:
    """Find the keys the tracks starting at start play.

    Each note command counts once per bank slot, program and key it plays, however often the code reaches it.
    """
    if positions is None:
        positions = sequence.positions()

    dialect = sequence.dialect
    setting, values = (_PICKING_SETTING, _PICKING_START) if dialect.picks_banks else (_SETTING, _START)
    first = positions[start]
    commands = sequence.commands
    reached = levels.follow(commands, positions, dialect.call_stack_depth, dialect.marks_loops, first).tracks
    variables = _read_variables([commands[place] for place in reached], setting)
    initial = State((*values, *(_initial(number, dialect) for number in variables)))
    code = Code(sequence.commands, positions, dialect.call_stack_depth, [first], setting, initial, dialect.marks_loops)
    shared: _Written = {}
    reopened: _Reopened = {}
    for _ in range(ROUNDS):
        walk = _Walk(code, dialect, variables, shared, reopened)
        walk.run([(FIRST_TRACK, first, (), initial)])
        if walk.settled():
            return walk.counted()

        for written, found in walk.written.items():
            shared.setdefault(written, set()).update(found)
        for track, states in walk.reopened().items():
            reopened.setdefault(track, set()).update(states)

    widened: _Reopened = {track: {tuple(None for _ in initial.values)} for track in reopened}
    walk = _Walk(code, dialect, variables, {written: {None} for written in shared}, widened)
    walk.run([(FIRST_TRACK, first, (), initial)])
    return walk.counted()


class _Walk:
    def __init__(
        self, code: Code, dialect: Dialect, variables: tuple[int, ...], shared: _Written, reopened: _Reopened
    ) -> None:
        self.code = code
        self.dialect = dialect
        # What other tracks wrote in the walk before, and what this walk finds
        self.shared = shared
        self.written: _Written = {}
        # The states of reopened tracks the walk before found, and what this walk finds of every track
        self.reopening = reopened
        self.track_states: dict[int, set[tuple[int | None, ...]]] = {}
        # Opening visits by the track they open
        self.openings: dict[int, int] = {}
        # Slots of the kept variables in State.values, after the settings
        self.variables = {number: len(code.setting) + slot for slot, number in enumerate(variables)}
        self.usage = KeyUsage()
        self.track = FIRST_TRACK
        self.seen: set[_Visit] = set()
        # Distinct visits per track and place
        self.states: dict[tuple[int, int], int] = {}
        # Velocities per note command and what it plays. Each command counts once there.
        self.heard: dict[tuple[int, int, int, int], tuple[int, int]] = {}

    def run(self, pending: list[_Visit]) -> None:
        seen = self.seen
        code = self.code
        while pending:
            visit = pending.pop()
            if visit in seen:
                continue

            if len(seen) >= MAX_VISITS:
                self.usage.partial = True
                return

            seen.add(visit)
            track, index, stack, state = visit
            self.track_states.setdefault(track, set()).add(state.values)
            if self.variables:
                place = (track, index)
                count = self.states.get(place, 0) + 1
                self.states[place] = count
                widened = self._widened(state) if count > MAX_STATES else state
                if widened != state:
                    state = widened
                    if (track, index, stack, state) in seen:
                        continue

                    seen.add((track, index, stack, state))

            command = code.at(index)
            if command is None:
                continue

            going = code_flow.going_on(code, index, stack, state)
            if state.compare or not command.conditional:
                self.track = track
                going = self._ran(track, index, command, state, going, pending)

            pending += [(track, *place) for place in going]

    def _ran(
        self, track: int, index: int, command: Command, state: State, going: list[Place], pending: list[_Visit]
    ) -> list[Place]:
        if isinstance(command, Note):
            self._note(index, command, state)
        elif isinstance(command, Simple) and command.opcode in self.code.setting:
            if isinstance(command.argument, int):
                return going

            encoding = encoding_of(command.opcode) or Encoding.VARIABLE_LENGTH
            slot = self.code.setting.index(command.opcode)
            return self._set(going, slot, self._values(command.argument, state, encoding))
        elif isinstance(command, ExCommand) and command.variable in self.variables:
            return self._variable_command(command, state, going)
        elif isinstance(command, OpenTrack) and command.target is not None and _opens(command, track):
            target = self.code.positions[command.target]
            self.openings[command.track] = self.openings.get(command.track, 0) + 1
            pending += [(command.track, target, (), opened) for opened in self._opened(command.track, state)]

        return going

    def _variable_command(self, command: ExCommand, state: State, going: list[Place]) -> list[Place]:
        number = command.variable
        assert number is not None
        slot = self.variables[number]
        values = self._read(number, state)
        arguments: list[int | None] = [0]
        if command.argument is not None:
            arguments = self._values(command.argument, state, Encoding.S16)
        opcode = command.opcode
        if opcode in COMPARING_EX_OPCODES:
            if None in values or None in arguments:
                return going

            compared = {
                COMPARISONS[opcode](value, argument)
                for value in values
                for argument in arguments
                if value is not None and argument is not None
            }
            return [place for place in going if place[2].compare in compared]

        if opcode == ExOpcode.RANDVAR:
            drawn: list[int | None] = []
            for limit in arguments:
                drawn += [None] if limit is None else _candidates(range(min(limit, 0), max(limit, 0) + 1))
            return self._write(going, number, slot, drawn)

        if opcode not in OPERATIONS:
            return going

        if opcode == ExOpcode.SETVAR:
            return self._write(going, number, slot, arguments)

        if None in values:
            return self._write(going, number, slot, [None])

        results = [
            None if argument is None or value is None else calculate(opcode, value, argument)
            for value in values
            for argument in arguments
        ]
        return self._write(going, number, slot, list(dict.fromkeys(results)))

    def _read(self, number: int, state: State) -> list[int | None]:
        """Return the values a variable can have, also from other tracks that write it."""
        own = state.values[self.variables[number]]
        if own is None or number not in LOCAL_AND_GLOBAL_VARIABLES:
            return [own]

        found: list[int | None] = [own]
        for (written, track), values in self.shared.items():
            if written == number and track != self.track:
                found += values

        found = list(dict.fromkeys(found))
        return [None] if None in found or len(found) > MAX_CANDIDATES else found

    def _write(self, going: list[Place], number: int, slot: int, values: list[int | None]) -> list[Place]:
        if number in LOCAL_AND_GLOBAL_VARIABLES:
            self.written.setdefault((number, self.track), set()).update(values)

        return self._set(going, slot, values)

    def _values(self, argument: Argument | None, state: State, encoding: Encoding) -> list[int | None]:
        """Return the values an argument can have, cast like the interpreter does."""
        if isinstance(argument, int):
            return [argument]

        if isinstance(argument, Random):
            low, high = sorted((argument.minimum, argument.maximum))
            values = _candidates(range(low, high + 1))
        elif isinstance(argument, Variable):
            values = self._read(argument.number, state) if argument.number in self.variables else [None]
        else:
            return [None]

        return list(dict.fromkeys(None if value is None else cast(value, encoding) for value in values))

    def _set(self, going: list[Place], slot: int, values: list[int | None]) -> list[Place]:
        changed = []
        for position, stack, state in going:
            for value in values:
                now = list(state.values)
                now[slot] = value
                changed.append((position, stack, replace(state, values=tuple(now))))

        return changed

    def _widened(self, state: State) -> State:
        """Forget the variables of a state. Loops that change them each pass get through this."""
        values = list(state.values)
        for slot in self.variables.values():
            values[slot] = None

        return replace(state, values=tuple(values))

    def settled(self) -> bool:
        """Whether the walk found no variable value or reopened track state that the one before didn't."""
        if not all(found <= self.shared.get(written, set()) for written, found in self.written.items()):
            return False

        return all(states <= self.reopening.get(track, set()) for track, states in self.reopened().items())

    def reopened(self) -> _Reopened:
        """Return the states of the tracks this walk opens more than once."""
        return {track: self.track_states.get(track, set()) for track, count in self.openings.items() if count > 1}

    def _opened(self, track: int, state: State) -> list[State]:
        """Return the states an opened track can start with."""
        starts = [self.code.start.values, *self.reopening.get(track, ())]
        if len(starts) > MAX_STATES:
            starts = [tuple(None for _ in self.code.start.values)]

        opened = []
        for start in dict.fromkeys(starts):
            values = list(start)
            for number, slot in self.variables.items():
                if number in LOCAL_AND_GLOBAL_VARIABLES:
                    values[slot] = state.values[slot]
            opened.append(State(tuple(values)))

        return opened

    def _note(self, index: int, note: Note, state: State) -> None:
        values = state.values
        program, transpose, velocity_range = values[_PROGRAM], values[_TRANSPOSE], values[_VELOCITY_RANGE]
        slot = values[_BANK] if self.dialect.picks_banks else 0
        if slot is None or not 0 <= slot < self.dialect.banks:
            # The player ignores a bank_select past its banks and keeps one this walk doesn't know.
            self.usage.unknown.add(None)
            return

        if program is None or program > MAX_PROGRAM:
            # The player ignores a program above MAX_PROGRAM in the same way.
            self.usage.unknown.add(slot)
            return

        program &= MAX_PROGRAM
        if transpose is None:
            self.usage.add_unknown_key(slot, program)
            return

        key = min(max(note.key + transpose, 0), MAX_KEY)
        if velocity_range is None:
            lowest, highest = 0, min(note.velocity, MAX_VELOCITY)
        else:
            lowest = highest = min(note.velocity * velocity_range // MAX_VELOCITY, MAX_VELOCITY)

        heard = (index, slot, program, key)
        known = self.heard.get(heard)
        if known is not None:
            lowest, highest = min(lowest, known[0]), max(highest, known[1])

        self.heard[heard] = (lowest, highest)

    def counted(self) -> KeyUsage:
        for (_, slot, program, key), (lowest, highest) in self.heard.items():
            self.usage.add(slot, program, key, lowest, highest)

        return self.usage


def _read_variables(commands: Iterable[Command | Data], setting: tuple[int, ...]) -> tuple[int, ...]:
    """Find the variables the settings read, also through the variable commands that change them."""
    read = {
        command.argument.number
        for command in commands
        if isinstance(command, Simple) and command.opcode in setting and isinstance(command.argument, Variable)
    }
    if not read:
        return ()

    changes = [
        (command.variable, command.argument.number)
        for command in commands
        if isinstance(command, ExCommand) and command.variable is not None and isinstance(command.argument, Variable)
    ]
    while True:
        more = {source for changed, source in changes if changed in read and source not in read}
        if not more:
            return tuple(sorted(read))

        read |= more


def _opens(command: OpenTrack, track: int) -> bool:
    """Whether the player opens the command's track. A track can't open itself."""
    return 0 <= command.track < TRACKS and command.track != track


def _initial(number: int, dialect: Dialect) -> int | None:
    """Return a variable's value at the start of a sound, None for those the game can set."""
    if number in TRACK_VARIABLES and dialect.track_variables:
        return VARIABLE_DEFAULT

    return None


def _candidates(values: range) -> list[int | None]:
    if len(values) > MAX_CANDIDATES:
        return [None]

    return list(dict.fromkeys(s16(value) for value in values))


__all__ = ["MAX_CANDIDATES", "MAX_STATES", "MAX_VISITS", "KeyUsage", "KeyUse", "key_usage"]
