"""Find the keys a JaiSeq sequence plays with each bank and program, without playing it.

key_usage() reads JAudio2 code. JAudio1 code has its own walk in jaudio1/key_usage.py, built on Walk from here.

Walk follows the tracks from an entry point like flow.follow() does: through calls, jump tables, loops, interrupt
handlers and child tracks. It keeps the bank, program and transposition each note sees. Child tracks start with
their parent's bank and program. Their notes add the transpositions of their ancestors, also ones set after the child
opened. The result is a KeyUsage keyed by IBNK ID. A gate note after a tied one starts no voice, so it isn't counted.

The walk also keeps the registers these settings and the notes read, as far as the sequence loads them. Random values
become every value up to MAX_CANDIDATES. Ports the game sets, tables and values the walk loses track of are unknown.
A note with an unknown bank or program is left out of the keys. One with an unknown key counts its program without
keys. Both leave the usage incomplete. A note with an unknown velocity counts at every velocity. Code the walk can't
follow, like data it runs into, makes the usage partial.

A port a track writes itself holds what it writes, also for the child tracks that read it. The walk takes the game
to leave such ports alone, since the sequence uses them to talk to its own tracks.
"""

import threading
import weakref
from collections.abc import Callable, Iterable, Mapping
from collections.abc import Sequence as Sequence_

from pysar_core.errors import PysarCoreError
from pysar_core.sequence.commands import Command, Data
from pysar_core.sequence.jaiseq.bytecode import Sequence
from pysar_core.sequence.jaiseq.commands import (
    GATE_VOICE,
    MAX_KEY,
    TIE,
    Instruction,
    Item,
    JumpTable,
    Note,
    Opcode,
    Register,
    Wait,
)
from pysar_core.sequence.jaiseq.dialect import Flow, JaiDialect, Points
from pysar_core.sequence.jaiseq.flow import MAX_TRACK_DEPTH, Code
from pysar_core.sequence.jaiseq.registers import (
    BYTE_REGISTERS,
    FLAG,
    PORT_REGISTERS,
    REGISTERS,
    U8,
    U16,
    U32,
    Operation,
    Pair,
)
from pysar_core.sequence.jaiseq.registers import SpecialRegister as Special
from pysar_core.sequence.jaiseq.tracks import DEFAULT_PROGRAM
from pysar_core.sequence.key_usage import MAX_CANDIDATES, MAX_STATES, MAX_VISITS, KeyUsage

JAUDIO2 = 2
MAX_VELOCITY = 0x7F
# The resume place of the call frame around a sound's entry. Returning there ends the track.
OUTSIDE = -1
# Register numbers below this view registers, at and above it the engine's ports and settings
FIRST_SPECIAL = 0x40
PORTS = 16
PORT_MASK = 0x0F

Values = tuple[int | None, ...]
# A call frame ("call" or "entry") or a loop ("loop" or "once") and the command it resumes at
Frame = tuple[str, int]
# The command index, the frames, the values, the entry its notes count for and the opening commands the track ran
Place = tuple[int, tuple[Frame, ...], Values, int | None, frozenset[int]]
# A note command, the entry it counts for and what it plays: (entry, index, bank, program, key)
_Played = tuple[int | None, int, int, int, int]
# Masks of the transpositions a track has after it ran an opening command, by command index. None is unknown.
Later = dict[int, int | None]
# Places a walk runs between calls of its pause
PAUSE_PLACES = 1024
# Walks that collect what tracks change after other tracks read it. Values still changing after them are unknown.
ROUNDS = 4
# Masks have a bit for each transposition modulo 256.
NO_TRANSPOSITION = 1
_MASK = (1 << (U8 + 1)) - 1

# Commands that go elsewhere than to the next command, as flow.py knows them
_MOVING = frozenset(
    {"jmp", "jmp_f", "jmp_table", "call", "call_f", "call_table", "ret", "ret_f", "loop_s", "loop_e"}
    | {"open_track", "open_track_bros", "set_interrupt", "set_int_table"}
)

# Codes cache the moves of their commands. The sounds of a sequence collection share one.
KEPT_CODES = 8
_codes: dict[int, tuple[weakref.ref[Sequence], Code]] = {}
_codes_lock = threading.Lock()


class Walk:
    """Follow the tracks of JaiSeq code and count the notes they play. Generation subclasses say what commands do.

    Values hold a track's settings, then from index kept on the state the walk forgets in loops that change it.

    Entry tables are the ids of jump tables whose targets start sounds of their own, like a JAudio1 SE engine's. Notes
    after a jump or call through one count for the target's command index until that call returns. Others count for
    None.

    Notes add the transpositions of the track's ancestors as they are then, so they can change after the track
    opened. later holds what an earlier walk found for each opening command. settled() says whether this walk found
    nothing new. settled_walk() repeats walks until then. A track that goes on to another entry stops counting the
    changes for the tracks it opened before. SE engines close those tracks before they start the next sound effect.

    Ports work alike. Subclasses that read ports a track writes itself add what's written to written. rewritten holds
    an earlier walk's.
    """

    def __init__(
        self,
        code: Code,
        start: Values,
        kept: int,
        entry_tables: frozenset[int] = frozenset(),
        later: Later | None = None,
        rewritten: frozenset[int | None] = frozenset(),
        pause: Callable[[], None] | None = None,
    ) -> None:
        self.code = code
        # Called now and then to let the caller wait while other work needs the process
        self.pause = pause
        self.depth = code.depth
        self.start = start
        self.kept = kept
        self.entry_tables = entry_tables
        self.later: Later = {} if later is None else later
        self.rewritten = rewritten
        self.found: Later = {}
        # By opening command: the transpositions every track it opened started with
        self.opened_with: Later = {}
        self.written: set[int | None] = set()
        self.usages: dict[int | None, KeyUsage] = {}
        self.partial = False
        self.seen: set[Place] = set()
        self.states: dict[tuple[int, int | None], int] = {}
        self.played: dict[_Played, tuple[int, int]] = {}
        # The entry of the place being run
        self.entry: int | None = None
        self.decoded: dict[int, Command | None] = {}

    def run(
        self,
        first: int,
        stack: tuple[Frame, ...] = (("call", OUTSIDE),),
        visits: int = MAX_VISITS,
        starts: Sequence_[Values] = (),
    ) -> None:
        """Walk from the command at first with the start values, or each of starts.

        Each start can have its own MAX_STATES states at a command before the walk forgets the kept state.
        """
        starts = starts or (self.start,)
        pending: list[Place] = [(first, stack, start, None, frozenset()) for start in starts]
        most = MAX_STATES * len(starts)
        seen = self.seen
        found = self.found
        pause = self.pause
        while pending:
            place = pending.pop()
            if place in seen:
                continue

            if pause is not None and not len(seen) % PAUSE_PLACES:
                pause()

            if len(seen) >= visits:
                self.partial = True
                return

            seen.add(place)
            index, stack, values, entry, opened = place
            if len(values) > self.kept:
                count = self.states.get((index, entry), 0) + 1
                self.states[index, entry] = count
                widened = self.widened(values) if count > most else values
                if widened != values:
                    values = widened
                    if (index, stack, values, entry, opened) in seen:
                        continue

                    seen.add((index, stack, values, entry, opened))

            if opened:
                totals = self.totals(values)
                for opener in opened:
                    found[opener] = _joined(found.get(opener, 0), totals)

            self.entry = entry
            for now in self.ran(index, values):
                pending += self._going_on(index, stack, now, entry, opened)

    def settled(self) -> bool:
        """Whether the walk found no transposition or port value that the one before it didn't."""
        if not self.written <= self.rewritten:
            return False

        return all(
            _within(mask, _joined(self.later.get(opener, 0), self.opened_with.get(opener, 0)))
            for opener, mask in self.found.items()
        )

    def ran(self, index: int, values: Values) -> list[Values]:
        """Return the values after running a command, one per outcome. Notes count through play()."""
        raise NotImplementedError

    def totals(self, values: Values) -> int | None:
        """Return the mask of transpositions a track's children add to their own now."""
        raise NotImplementedError

    def child(self, index: int, values: Values, above: int | None, stack: tuple[Frame, ...]) -> Values | None:
        """Return the values a track opened by the command at index starts with. None opens none.

        Args:
            above: The mask of transpositions its ancestors can have while it plays.
            stack: The opener's frames.
        """
        raise NotImplementedError

    def command(self, index: int) -> Command | None:
        """Return the command at index.

        The decoder keeps bytes as data where other code points into them. A command that fills such data and only
        goes on to the next one is read from it. None stands for other data.
        """
        item = self.code.commands[index]
        if isinstance(item, Command):
            return item

        if index not in self.decoded:
            self.decoded[index] = _plain_command(item, self.code.dialect)

        return self.decoded[index]

    def widened(self, values: Values) -> Values:
        """Forget the kept state. Loops that change it each pass get through this."""
        return (*values[: self.kept], *(None for _ in values[self.kept :]))

    def play(self, index: int, bank: int, program: int, key: int, lowest: int, highest: int) -> None:
        """Count a note command of the place being run at the velocities given."""
        played = (self.entry, index, bank, program, key)
        known = self.played.get(played)
        if known is not None:
            lowest, highest = min(lowest, known[0]), max(highest, known[1])

        self.played[played] = (lowest, highest)

    def gave_up(self) -> None:
        """Note that the walk can't follow the place being run. Code outside the entries can go anywhere then."""
        if self.entry is None:
            self.partial = True
        else:
            self.usage().partial = True

    def usage(self) -> KeyUsage:
        """Return the usage of the place being run."""
        usage = self.usages.get(self.entry)
        if usage is None:
            usage = self.usages[self.entry] = KeyUsage()

        return usage

    def counted(self) -> dict[int | None, KeyUsage]:
        """Return the usage of each entry. Entries without notes may be missing."""
        for (entry, _, bank, program, key), (lowest, highest) in self.played.items():
            self.entry = entry
            self.usage().add(bank, program, key, lowest, highest)

        for usage in self.usages.values():
            usage.partial |= self.partial

        return self.usages

    def _going_on(
        self, index: int, stack: tuple[Frame, ...], values: Values, entry: int | None, opened: frozenset[int]
    ) -> list[Place]:
        move = self.code.move(index)
        does = move.does.name
        following = index + 1
        going: list[Place] = []
        if does == "STOP" and index < len(self.code.commands):
            if self.command(index) is not None:
                return [(following, stack, values, entry, opened)]

            # The track runs into bytes the decoder took for data. The engine may run them as code.
            self.gave_up()
        if does in ("STOP", "END"):
            return going

        if does == "OPEN":
            totals = self.totals(values)
            known = self.opened_with.get(index, _MASK)
            self.opened_with[index] = None if known is None or totals is None else known & totals
            above = _joined(totals, self.later.get(index, 0))
            child = self.child(index, values, above, stack)
            if child is not None:
                going += [(target, (), child, entry, frozenset()) for target in move.targets]
            opened |= {index}

        if move.conditional or does in ("NEXT", "OPEN", "INTERRUPT"):
            going.append((following, stack, values, entry, opened))

        enters = does in ("JUMP", "CALL") and self._enters(index)
        # Entries start with their own opening commands. Keeping the others' would multiply the places.
        entered = frozenset() if enters else opened
        if does == "JUMP":
            going += [(target, stack, values, target if enters else entry, entered) for target in move.targets]
        elif does == "CALL":
            if not move.targets or len(stack) >= self.depth:
                going.append((following, stack, values, entry, opened))
            else:
                frame = ("entry" if enters else "call", following)
                for target in move.targets:
                    going.append((target, (*stack, frame), values, target if enters else entry, entered))
        elif does == "RET":
            going.append(_returned(stack, following, values, entry, opened))
        elif does == "LOOP_START":
            kind = "loop" if move.repeats else "once"
            frames = (*stack, (kind, following)) if len(stack) < self.depth else stack
            going.append((following, frames, values, entry, opened))
        elif does == "LOOP_END":
            going += _looped(stack, following, values, entry, opened)
        elif does == "INTERRUPT":
            going += [(target, (), values, entry, opened) for target in move.targets]

        return [place for place in going if place[0] != OUTSIDE]

    def _enters(self, index: int) -> bool:
        if not self.entry_tables:
            return False

        command = self.code.commands[index]
        operands = command.operands if isinstance(command, Instruction) else ()
        return any(isinstance(operand, JumpTable) and id(operand) in self.entry_tables for operand in operands)


def settled_walk(make: Callable[[Later, frozenset[int | None]], Walk], run: Callable[[Walk], None]) -> Walk:
    """Repeat walks made by make() with what the one before found, until one finds nothing new.

    After ROUNDS walks the last one takes what changed later as unknown.
    """
    later: Later = {}
    rewritten: frozenset[int | None] = frozenset()
    for _ in range(ROUNDS):
        walk = make(later, rewritten)
        run(walk)
        if walk.settled():
            return walk

        later = {opener: _joined(later.get(opener, 0), walk.found.get(opener, 0)) for opener in {*later, *walk.found}}
        rewritten |= walk.written

    walk = make(dict.fromkeys(later), frozenset({None}))
    run(walk)
    return walk


def masked(values: Iterable[int]) -> int:
    """Return the mask of transpositions with these values."""
    mask = 0
    for value in values:
        mask |= 1 << (value & U8)

    return mask


def shifted(mask: int, by: int) -> int:
    """Add by to each transposition of a mask."""
    by &= U8
    return (mask << by | mask >> (U8 + 1 - by)) & _MASK


def transpositions(mask: int) -> list[int]:
    """Return the transpositions of a mask, modulo 256."""
    found = []
    while mask:
        lowest = mask & -mask
        found.append(lowest.bit_length() - 1)
        mask ^= lowest

    return found


def _joined(mask: int | None, other: int | None) -> int | None:
    return None if mask is None or other is None else mask | other


def _within(mask: int | None, other: int | None) -> bool:
    if other is None:
        return True

    return mask is not None and not mask & ~other


def _plain_command(item: Item, dialect: JaiDialect) -> Command | None:
    if not isinstance(item, Data) or dialect.reader is None or not item.data:
        return None

    try:
        found = dialect.reader(memoryview(item.data), 0, dialect)
    except PysarCoreError:
        return None

    command = found.command
    if found.end != len(item.data) or any(points is not Points.DATA for _, points, _ in found.addresses):
        return None

    if isinstance(command, Instruction):
        info = dialect.info(command.opcode)
        if info.flow is not Flow.NEXT or info.name in _MOVING:
            return None

    return None if isinstance(command, Note) else command


def code_of(sequence: Sequence, positions: dict[Item, int]) -> Code:
    """Return a Code for the sequence, shared by the sounds that start in it."""
    with _codes_lock:
        kept = _codes.pop(id(sequence), None)
        if kept is not None and kept[0]() is sequence:
            _codes[id(sequence)] = kept
            return kept[1]

        code = Code(sequence, positions)
        _codes[id(sequence)] = (weakref.ref(sequence), code)
        while len(_codes) > KEPT_CODES:
            del _codes[next(iter(_codes))]

        return code


def _returned(
    stack: tuple[Frame, ...], following: int, values: Values, entry: int | None, opened: frozenset[int]
) -> Place:
    # The engine keeps calls and loops on one stack and a return pops whatever is on top.
    if not stack:
        return following, stack, values, entry, opened

    kind, resume = stack[-1]
    return resume, stack[:-1], values, None if kind == "entry" else entry, opened


def _looped(
    stack: tuple[Frame, ...], following: int, values: Values, entry: int | None, opened: frozenset[int]
) -> list[Place]:
    if not stack:
        return [(following, stack, values, entry, opened)]

    kind, resume = stack[-1]
    going = [(following, stack[:-1], values, entry, opened)]
    if kind != "once":
        going.append((resume, stack, values, entry, opened))

    return going


def set_value(values: Values, slot: int, value: int | None) -> Values:
    if values[slot] == value:
        return values

    return (*values[:slot], value, *values[slot + 1 :])


def s8(value: int) -> int:
    value &= U8
    return value - 0x100 if value & 0x80 else value


#
# JAudio2
#

# Values: the settings and the track's depth, then the kept ports and registers. _ABOVE is the mask of transpositions
# the track's ancestors can have.
# _TIED is whether the last gate note tied.
_BANK, _PROGRAM, _TRANSPOSE, _ABOVE, _DEPTH, _TIED = range(6)
_START = (0, DEFAULT_PROGRAM, 0, NO_TRANSPOSITION, 0, 0)
_SETTINGS: dict[int, int] = {Special.BANK: _BANK, Special.PROGRAM: _PROGRAM, Special.TRANSPOSE: _TRANSPOSE}

_COMPUTED: dict[int, Callable[[int, int], int]] = {
    Operation.ADD: lambda current, operand: (current + operand) & U32,
    Operation.SUBTRACT: lambda current, operand: (current - operand) & U32,
    Operation.AND: lambda current, operand: current & operand,
    Operation.OR: lambda current, operand: current | operand,
    Operation.XOR: lambda current, operand: current ^ operand,
    Operation.SHIFT_LEFT: lambda current, operand: current << operand & U32 if operand & 0x3F < 32 else 0,
    Operation.SHIFT_RIGHT: lambda current, operand: current >> operand if operand & 0x3F < 32 else 0,
}
# Register commands by the operands of their destination and their source. None is a source the walk doesn't read.
_WRITES: dict[int, tuple[int, int | None]] = {
    Opcode.REG_LOAD: (0, 1),
    Opcode.REG: (1, 2),
    Opcode.REG_I: (1, 2),
    Opcode.REG_UNI: (1, None),
    Opcode.REG_TBL_LOAD: (1, None),
    Opcode.READ_PORT: (1, None),
    Opcode.PARENT_READ_PORT: (1, None),
    Opcode.CHILD_READ_PORT: (1, None),
}
# Note commands by the operands of their key and velocity
_KEYED_NOTES: dict[int, tuple[int, int]] = {Opcode.NOTE_ON: (0, 2), Opcode.NOTE: (1, 2)}
# Gate note flags the walk doesn't know
_UNKNOWN_FLAGS = -1
_PICKS = (Opcode.BANK_PRG, Opcode.BANK, Opcode.PRG)
# Commands an opener runs before its first wait after opening a track. The track starts with the ports they write.
LOOKAHEAD = 256
CHILD_SHIFT = 4
# The view registers by the registers they view: 16 bits each, or the high or low byte of one
_VIEWS: dict[int, tuple[int, ...]] = {
    Pair.AB: (0, 1),
    Pair.XY: (4, 5),
    Pair.X_HIGH: (4,),
    Pair.X_LOW: (4,),
    Pair.Y_HIGH: (5,),
    Pair.Y_LOW: (5,),
    Pair.R6: (6, 7),
    Pair.R8: (8, 9),
    Pair.R10: (10, 11),
    Pair.R12: (10, 11),
}
_HIGH_BYTES = (Pair.X_HIGH, Pair.Y_HIGH)


def key_usage(
    sequence: Sequence,
    start: Command,
    positions: dict[Item, int] | None = None,
    inputs: Sequence_[Mapping[int, int]] = (),
) -> KeyUsage:
    """Find the keys the tracks starting at start play, by IBNK ID and program.

    Each note command counts once per bank, program and key it plays, however often the code reaches it.

    Args:
        inputs: The port values the game can start the sound with, one mapping per way. Ports left out are unknown.
            Empty means every port the game sets is unknown.
    """
    if sequence.dialect.generation != JAUDIO2:
        raise ValueError(f"expected a JAudio2 sequence, got generation {sequence.dialect.generation!r}")

    if positions is None:
        positions = sequence.positions()

    code = code_of(sequence, positions)
    first = positions[start]
    walk = settled_walk(lambda later, rewritten: _Walk2(code, (), (), later, rewritten), lambda walk: walk.run(first))
    usage = walk.counted().get(None, KeyUsage(partial=walk.partial))
    if usage.complete:
        return usage

    # Only code that reads registers and ports needs them kept. Keeping all of them would multiply the states.
    reached = [sequence.commands[index] for index in sorted({place[0] for place in walk.seen})]
    registers = _read_registers(reached)
    ports = _ports_kept(reached, {port for ways in inputs for port in ways})
    if not registers and not ports:
        return usage

    def run(walk: Walk) -> None:
        assert isinstance(walk, _Walk2)
        walk.run(first, starts=walk.starts)

    walk = settled_walk(lambda later, rewritten: _Walk2(code, registers, ports, later, rewritten, inputs), run)
    return walk.counted().get(None, KeyUsage(partial=walk.partial))


class _Walk2(Walk):
    def __init__(
        self,
        code: Code,
        registers: tuple[int, ...],
        ports: tuple[int, ...],
        later: Later,
        rewritten: frozenset[int | None],
        inputs: Sequence_[Mapping[int, int]] = (),
    ) -> None:
        # The kept state after the settings: the track's own ports, its parent's ports, then the registers
        self.ports = {number: len(_START) + slot for slot, number in enumerate(ports)}
        self.parent_ports = {number: len(_START) + len(ports) + slot for slot, number in enumerate(ports)}
        first_register = len(_START) + 2 * len(ports)
        self.registers = {number: first_register + slot for slot, number in enumerate(registers)}
        # The game may set the ports of the sound's track.
        start = (*_START, *(None for _ in range(2 * len(ports))), *(0 for _ in registers))
        super().__init__(code, start, len(_START), later=later, rewritten=rewritten)
        self.starts = [_with_ports(start, self.ports, ways) for ways in inputs]
        self.child_writes = any(
            isinstance(item, Instruction) and item.opcode == Opcode.CHILD_WRITE_PORT for item in code.commands
        )
        # Only code with ties needs them kept. Keeping them would multiply the states.
        self.ties = any(
            (isinstance(item, Note) and item.voice == GATE_VOICE and item.flags & TIE)
            or (isinstance(item, Instruction) and item.opcode == Opcode.NOTE)
            for item in code.commands
        )

    def ran(self, index: int, values: Values) -> list[Values]:
        command = self.command(index)
        if isinstance(command, Note):
            gate = command.flags if command.voice == GATE_VOICE else None
            return self._note(index, command.key, command.velocity, gate, values)

        if not isinstance(command, Instruction):
            return [values]

        opcode, operands = command.opcode, command.operands
        notes = _KEYED_NOTES.get(opcode)
        if notes is not None:
            key, velocity = (self._operand(operands, at, values) for at in notes)
            gate = None
            if opcode == Opcode.NOTE:
                flags = self._operand(operands, 0, values)
                gate = _UNKNOWN_FLAGS if flags is None else flags
            return self._note(index, key, velocity, gate, values)

        if opcode in _PICKS:
            # These set the track's settings without a register write, so the flag stays.
            value = self._operand(operands, 0, values)
            if opcode == Opcode.BANK_PRG:
                values = _setting(values, _BANK, None if value is None else value >> 8)
                return [_setting(values, _PROGRAM, value)]

            return [_setting(values, _BANK if opcode == Opcode.BANK else _PROGRAM, value)]

        if opcode == Opcode.WRITE_PORT:
            return [self._write_port(values, operands[0], self._operand(operands, 1, values))]

        writes = _WRITES.get(opcode)
        if writes is None:
            return [values]

        destination, source = writes
        number = operands[destination] if destination < len(operands) else None
        if not isinstance(number, int):
            return [self.widened(_setting(_setting(_setting(values, _BANK, None), _PROGRAM, None), _TRANSPOSE, None))]

        operand = None if source is None else self._operand(operands, source, values)
        operation = operands[0] if opcode in (Opcode.REG, Opcode.REG_I, Opcode.REG_UNI) else Operation.LOAD
        if not isinstance(operation, int):
            results: list[int | None] = [None]
        elif opcode in (Opcode.REG_LOAD, Opcode.REG, Opcode.REG_I):
            results = self._computed(operation, number, operand, values)
        elif opcode == Opcode.REG_UNI and operation == Operation.NEGATE:
            current = self._read(number, values)
            results = [None if current is None else -current & U32]
        elif opcode == Opcode.REG_UNI:
            return [values]
        elif opcode in (Opcode.READ_PORT, Opcode.PARENT_READ_PORT):
            results = self._port(operands[0], values, opcode == Opcode.PARENT_READ_PORT)
        else:
            results = [None]

        if operation == Operation.COMPARE:
            number = FLAG
        elif operation == Operation.MULTIPLY:
            number = Pair.XY
        return [self._write(values, number, result) for result in results]

    def totals(self, values: Values) -> int | None:
        transpose, above = values[_TRANSPOSE], values[_ABOVE]
        return None if transpose is None or above is None else shifted(above, transpose)

    def child(self, index: int, values: Values, above: int | None, stack: tuple[Frame, ...]) -> Values | None:
        depth = values[_DEPTH]
        assert depth is not None
        if depth >= MAX_TRACK_DEPTH:
            return None

        # New tracks start with zeroed registers. They read their parent's ports as it has them now.
        own = [values[slot] for slot in self.ports.values()]
        kept = (*self._first_ports(index, values, stack), *own, *(0 for _ in self.registers))
        return values[_BANK], values[_PROGRAM], 0, above, depth + 1, 0, *kept

    def _first_ports(self, index: int, values: Values, stack: tuple[Frame, ...]) -> list[int | None]:
        """Return the ports a track opened at index reads first.

        The engine runs a new track after its opener's commands of the tick. The track starts with zeroed ports and
        reads what the opener wrote to them by then. Ports the opener can write later are unknown.
        """
        if not self.child_writes or not self.ports:
            return [0 for _ in self.ports]

        unknown: list[int | None] = [None for _ in self.ports]
        child = self.code.move(index).child
        if child is None:
            return unknown

        written: dict[int, int | None] = {}
        place, frames = index + 1, list[int]()
        for _ in range(LOOKAHEAD):
            command = self.command(place) if 0 <= place < len(self.code.commands) else None
            ends = None if command is None else self._ends_tick(place, command, values)
            if ends is None:
                return unknown
            if ends:
                break

            if isinstance(command, Instruction) and command.opcode == Opcode.CHILD_WRITE_PORT:
                target = command.operands[0] if command.operands else None
                if not isinstance(target, int):
                    return unknown
                if target >> CHILD_SHIFT == child:
                    value = self._operand(command.operands, 1, values)
                    written[target & PORT_MASK] = None if value is None else value & U16

            outcomes = set(self.ran(place, values))
            following = self._straight(place, frames)
            if len(outcomes) != 1 or following is None:
                return unknown

            values, place = outcomes.pop(), following
        else:
            return unknown

        resumes = [place, *frames, *(resume for _, resume in stack if resume != OUTSIDE)]
        later = self._child_writes_from(resumes, child)
        if later is None:
            return unknown

        return [None if port in later else written.get(port, 0) for port in self.ports]

    def _ends_tick(self, place: int, command: Command, values: Values) -> bool | None:
        """Whether a command ends its track's tick. None if the walk can't tell."""
        if isinstance(command, Wait):
            return command.ticks != 0

        if isinstance(command, Note):
            return command.voice == GATE_VOICE

        if isinstance(command, Instruction) and command.opcode in (Opcode.WAIT, Opcode.WAIT_BYTE):
            ticks = self._operand(command.operands, 0, values)
            return None if ticks is None else ticks != 0

        if isinstance(command, Instruction) and command.opcode == Opcode.NOTE:
            return True

        return self.code.move(place).does.name == "END"

    def _straight(self, place: int, frames: list[int]) -> int | None:
        """Return where the code goes on from place without branching, None if it may branch."""
        move = self.code.move(place)
        does = move.does.name
        if move.conditional:
            return None

        if does in ("NEXT", "OPEN", "INTERRUPT"):
            return place + 1

        if does == "JUMP" and len(move.targets) == 1:
            return move.targets[0]

        if does == "CALL" and len(move.targets) == 1:
            frames.append(place + 1)
            return move.targets[0]

        if does == "RET" and frames:
            return frames.pop()

        return None

    def _child_writes_from(self, places: list[int], child: int) -> set[int] | None:
        """Return the ports of a child that code from these places can write. None if a write doesn't say whose."""
        ports = set()
        for place in places:
            for reached in self.code.reach(place).places:
                command = self.code.commands[reached]
                if not isinstance(command, Instruction) or command.opcode != Opcode.CHILD_WRITE_PORT:
                    continue

                target = command.operands[0] if command.operands else None
                if not isinstance(target, int):
                    return None
                if target >> CHILD_SHIFT == child:
                    ports.add(target & PORT_MASK)

        return ports

    def _computed(self, operation: int, number: int, operand: int | None, values: Values) -> list[int | None]:
        if operation == Operation.LOAD:
            return [operand]

        if operation == Operation.RANDOM:
            if operand is None or not 0 < operand <= MAX_CANDIDATES:
                return [None]
            return list(range(operand))

        current = self._read(number, values)
        if current is None or operand is None:
            return [None]

        if operation == Operation.COMPARE:
            return [(current - operand) & U32]

        computed = _COMPUTED.get(operation)
        return [None if computed is None else computed(current, operand)]

    def _port(self, port: object, values: Values, parents: bool) -> list[int | None]:
        slot = (self.parent_ports if parents else self.ports).get(port) if isinstance(port, int) else None
        value = None if slot is None else values[slot]
        if value is None or not parents:
            return [value]

        found = list(dict.fromkeys((value, *self.rewritten)))
        return [None] if None in found or len(found) > MAX_CANDIDATES else found

    def _write_port(self, values: Values, port: object, value: int | None) -> Values:
        slot = self.ports.get(port) if isinstance(port, int) else None
        if slot is None:
            return values

        value = None if value is None else value & U16
        self.written.add(value)
        return set_value(values, slot, value)

    def _operand(self, operands: tuple[object, ...], at: int, values: Values) -> int | None:
        operand = operands[at] if at < len(operands) else None
        if isinstance(operand, int):
            return operand

        return self._read(operand.number, values) if isinstance(operand, Register) else None

    def _read(self, number: int, values: Values) -> int | None:
        viewed = _VIEWS.get(number)
        if viewed is not None:
            parts = [self._read(part, values) for part in viewed]
            if None in parts:
                return None
            if len(parts) == 2:
                high, low = parts
                assert high is not None and low is not None
                return (high & U8) << 8 | low & U8 if number == Pair.AB else high << 16 | low

            (word,) = parts
            assert word is not None
            return word >> 8 if number in _HIGH_BYTES else word & U8

        slot = _SETTINGS.get(number)
        if slot is None and number in PORT_REGISTERS:
            slot = self.ports.get(number - Special.PORTS)
        if slot is None:
            slot = self.registers.get(number)

        return None if slot is None else values[slot]

    def _write_view(self, values: Values, number: int, value: int | None) -> Values:
        viewed = _VIEWS[number]
        if len(viewed) == 2:
            if number == Pair.AB:
                parts = (None, None) if value is None else (value >> 8 & U8, value & U8)
            else:
                parts = (None, None) if value is None else (value >> 16 & U16, value & U16)
            for part, written in zip(viewed, parts, strict=True):
                values = self._write_register(values, part, written)
            return values

        (word,) = viewed
        old = self._read(word, values)
        if old is None or value is None:
            return self._write_register(values, word, None)

        if number in _HIGH_BYTES:
            return self._write_register(values, word, (old & U8) | (value & U8) << 8)

        return self._write_register(values, word, (old & ~U8 & U16) | (value & U8))

    def _write_register(self, values: Values, number: int, value: int | None) -> Values:
        slot = self.registers.get(number)
        if slot is None:
            return values

        return set_value(values, slot, None if value is None else value & (U8 if number < BYTE_REGISTERS else U16))

    def _write(self, values: Values, number: int, value: int | None) -> Values:
        flag = self.registers.get(FLAG)
        if flag is not None and number != FLAG:
            values = set_value(values, flag, None if value is None else value & U16)

        setting = _SETTINGS.get(number)
        if setting is not None:
            return _setting(values, setting, value)

        if number in PORT_REGISTERS:
            return self._write_port(values, number - Special.PORTS, value)

        if number < REGISTERS:
            return self._write_register(values, number, value)

        if number in _VIEWS:
            return self._write_view(values, number, value)

        return values

    def _note(
        self, index: int, key: int | None, velocity: int | None, gate: int | None, values: Values
    ) -> list[Values]:
        """Count a note and return the values after it.

        A sweeping note picks its region with its own key like others. It only starts lower or higher.

        Args:
            gate: The flags of a gate note, _UNKNOWN_FLAGS if the walk doesn't know them. None for a voice note.
        """
        bank, program, totals = values[_BANK], values[_PROGRAM], self.totals(values)
        after = values
        if gate is not None and self.ties:
            after = set_value(values, _TIED, None if gate == _UNKNOWN_FLAGS else 1 if gate & TIE else 0)

        # A gate note after a tied one continues the voice still playing. It picks no region.
        if gate is not None and values[_TIED] == 1:
            return [after]

        if key is None or totals is None or bank is None or program is None:
            self._unknown_key(values)
            return [after]

        lowest, highest = (0, MAX_VELOCITY) if velocity is None else (min(velocity & U8, MAX_VELOCITY),) * 2
        for total in transpositions(totals):
            played = (key + total) & U8
            if played <= MAX_KEY:
                self.play(index, bank, program, played, lowest, highest)

        return [after]

    def _unknown_key(self, values: Values) -> None:
        bank, program = values[_BANK], values[_PROGRAM]
        usage = self.usage()
        if bank is None:
            usage.unknown.add(None)
        elif program is None:
            usage.unknown.add(bank)
        else:
            usage.add_unknown_key(bank, program)


def _read_registers(commands: Iterable[Item]) -> tuple[int, ...]:
    """Find the view registers that settings, notes and port writes read, also through the commands that change them."""
    read: set[int] = set()
    changes: list[tuple[int, int]] = []
    for command in commands:
        if not isinstance(command, Instruction):
            continue

        opcode, operands = command.opcode, command.operands
        if opcode in _PICKS or opcode in _KEYED_NOTES or opcode == Opcode.WRITE_PORT:
            read |= {operand.number for operand in operands if isinstance(operand, Register)}
        elif opcode == Opcode.REG and len(operands) > 2:
            destination, source = operands[1], operands[2]
            if isinstance(destination, int) and isinstance(source, Register):
                changes.append((destination, source.number))

    read |= {source for destination, source in changes if destination in _SETTINGS or destination in PORT_REGISTERS}
    while True:
        read |= {part for number in read for part in _VIEWS.get(number, ())}
        viewing = {number for number, parts in _VIEWS.items() if read.intersection(parts)}
        more = {source for destination, source in changes if destination in read | viewing and source not in read}
        if not more:
            return tuple(sorted(number for number in read if number < REGISTERS))

        read |= more


def _ports_kept(commands: Iterable[Item], inputs: set[int]) -> tuple[int, ...]:
    """Find the ports the code reads that its children don't write, and the ports the game starts it with."""
    read: set[int] = set(inputs)
    others: set[int] = set()
    for command in commands:
        if not isinstance(command, Instruction):
            continue

        opcode, operands = command.opcode, command.operands
        port = operands[0] if operands else None
        if opcode == Opcode.PARENT_WRITE_PORT:
            if not isinstance(port, int):
                return ()
            others.add(port & PORT_MASK)
        elif opcode in (Opcode.READ_PORT, Opcode.PARENT_READ_PORT) and isinstance(port, int) and port < PORTS:
            read.add(port)

        for operand in operands:
            if isinstance(operand, Register) and operand.number in PORT_REGISTERS:
                read.add(operand.number - Special.PORTS)

    return tuple(sorted(read - others))


def _with_ports(start: Values, ports: dict[int, int], ways: Mapping[int, int]) -> Values:
    for port, value in ways.items():
        slot = ports.get(port)
        if slot is not None:
            start = set_value(start, slot, value & U16)

    return start


def _setting(values: Values, slot: int, value: int | None) -> Values:
    """Set the bank, program or transposition with the width the engine keeps."""
    if value is not None:
        value = s8(value) if slot == _TRANSPOSE else value & U8

    return set_value(values, slot, value)


__all__ = [
    "NO_TRANSPOSITION",
    "OUTSIDE",
    "Frame",
    "Later",
    "Walk",
    "code_of",
    "key_usage",
    "masked",
    "s8",
    "set_value",
    "settled_walk",
    "shifted",
    "transpositions",
]
