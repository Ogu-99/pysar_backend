"""Discover sound-effect entry points in JAudio1 sequence engines.

read_se_engine() follows the engine tracks and jump tables using the archive's category counts. SeEngine turns a sound
ID into a sequence entry and a PortRequest. It preserves the game-side protocol needed to trigger that sound.
"""

from collections import Counter
from collections.abc import Mapping
from collections.abc import Sequence as Items
from dataclasses import dataclass, field, replace
from functools import cached_property
from typing import Any

from pysar_core.binary import Buffer
from pysar_core.errors import FormatError
from pysar_core.sequence.commands import Command
from pysar_core.sequence.jaiseq.bytecode import Sequence, decode_placed, decode_to_tables, ends_flow, references_of
from pysar_core.sequence.jaiseq.commands import Instruction, Item, JumpTable, Register
from pysar_core.sequence.jaiseq.dialect import JaiDialect
from pysar_core.sequence.jaiseq.jaudio1.dialect import JAUDIO1
from pysar_core.sequence.jaiseq.jaudio1.opcodes import Opcode1
from pysar_core.sequence.jaiseq.jaudio1.player import Jai1Player, PortRequest
from pysar_core.sequence.jaiseq.player import Bytecode

START = "start"
CATEGORY_DEPTH = 2
MANAGER_TRACKS = 16


@dataclass(frozen=True, slots=True)
class SePorts:
    delay: int = 3
    fx_line: int = 6
    index: int = 4
    start: int = 0
    status: int = 2
    done: int = 0


JAI_PORTS = SePorts()


@dataclass(eq=False)
class SeEngine:
    sequence: Sequence
    tables: list[JumpTable | None]
    tracks: list[tuple[int, ...] | None]
    ports: list[SePorts] = field(default_factory=list)
    offsets: list[int] | None = None

    @cached_property
    def bytecode(self) -> Bytecode:
        return Bytecode(self.sequence)

    def entry(self, category: int, index: int) -> Command | None:
        table = self.tables[category] if 0 <= category < len(self.tables) else None
        if table is None or not 0 <= index < len(table.targets):
            return None

        return table.targets[index]

    def counts(self) -> list[int]:
        return [0 if table is None else len(table.targets) for table in self.tables]

    def request(self, category: int, index: int, delay: int = 0, fx_line: int = 0) -> PortRequest:
        counts = self.counts()
        path = self.tracks[category] if 0 <= category < len(self.tracks) else None
        if path is None or not 0 <= index < counts[category]:
            raise ValueError(f"sound-effect engine has no sound at category {category!r} and index {index!r}")

        used = self.ports[category] if category < len(self.ports) else JAI_PORTS
        ports = {used.delay: delay, used.fx_line: fx_line, used.index: index}
        ports[used.start] = 1
        return PortRequest(path, ports, (used.status, used.done))

    def player(self, category: int, index: int, **settings: Any) -> Jai1Player:
        request = self.request(category, index)
        return Jai1Player(self.bytecode, START, request=request, **settings)


def read_se_engine(
    data: Buffer, counts: Items[int], start: int = 0, channels: Items[int] | None = None, dialect: JaiDialect = JAUDIO1
) -> SeEngine:
    labels = {START: start}

    skeleton, found = decode_to_tables(data, labels, dialect)
    firsts = _first_tracks(_tracks_with_tables(skeleton), counts, channels)
    places = {category: found[table] for category, (_, table) in firsts.items()}
    sizes = {place: counts[category] for category, place in places.items()}
    sequence, offsets = decode_placed(data, labels, dialect, table_sizes=sizes)
    by_offset = dict(zip(offsets, sequence.commands, strict=True))
    tracks = dict(_tracks_with_tables(sequence))
    positions = sequence.positions()
    engine = SeEngine(sequence, [], [], offsets=offsets)

    for category in range(len(counts)):
        path = firsts[category][0] if category in firsts else ()
        item = by_offset.get(places[category]) if category in places else None
        table = item if isinstance(item, JumpTable) else None
        code = None if table is None else tracks.get(path)
        engine.tables.append(table)
        engine.tracks.append(None if code is None else path)
        engine.ports.append(JAI_PORTS if code is None else _ports_of(code, positions))

    return engine


@dataclass(slots=True)
class _Code:
    children: list[tuple[int, Command]] = field(default_factory=list)
    table: JumpTable | None = None
    commands: list[Command] = field(default_factory=list)


def _first_tracks(
    found: list[tuple[tuple[int, ...], _Code]], counts: Items[int], channels: Items[int] | None
) -> dict[int, tuple[tuple[int, ...], JumpTable]]:
    tables = {path: code.table for path, code in found if code.table is not None}
    wanted = [category for category, count in enumerate(counts) if count]
    if channels is not None and len(channels) >= len(counts):
        firsts: dict[int, tuple[tuple[int, ...], JumpTable]] = {}
        for category in wanted:
            track = sum(channels[:category])
            path: tuple[int, ...] = (track // MANAGER_TRACKS, track % MANAGER_TRACKS)
            table = tables.get(path)
            if table is not None:
                firsts[category] = path, table

        distinct = {id(table) for _, table in firsts.values()}
        if len(firsts) == len(wanted) == len(distinct):
            return firsts

    ordered: list[tuple[tuple[int, ...], JumpTable]] = []
    for path, table in tables.items():
        if all(table is not other for _, other in ordered):
            ordered.append((path, table))

    if len(ordered) < len(wanted):
        raise FormatError(f"sound-effect engine has {len(ordered)} categories, expected {len(wanted)}")

    return dict(zip(wanted, ordered, strict=False))


def _ports_of(code: _Code, positions: Mapping[Item, int]) -> SePorts:
    commands = sorted(code.commands, key=positions.__getitem__)
    calls = [
        index
        for index, command in enumerate(commands)
        if any(isinstance(target, JumpTable) for target in references_of(command))
    ]
    before = commands[: calls[0]] if calls else commands
    ports = JAI_PORTS
    register = _register_of(commands[calls[0]]) if calls else None
    index_port = None if register is None else _port_read_into(before, register)
    if index_port is not None:
        ports = replace(ports, index=index_port)

    for position, command in enumerate(before):
        waited = _waits_for(command)
        delay = None if waited is None else _port_read_into(before[:position], waited)
        if delay is not None:
            ports = replace(ports, delay=delay)
            break

    written = Counter(
        command.operands[0]
        for command in commands
        if isinstance(command, Instruction)
        and command.opcode == Opcode1.WRITE_PORT
        and isinstance(command.operands[0], int)
    )
    if written:
        ports = replace(ports, status=written.most_common(1)[0][0])

    return ports


def _is(command: Command, opcode: Opcode1) -> bool:
    return isinstance(command, Instruction) and command.opcode == opcode


def _register_of(command: Command) -> int | None:
    if not isinstance(command, Instruction):
        return None

    found = [operand for operand in command.operands if isinstance(operand, Register)]
    return found[0].number if found else None


def _waits_for(command: Command) -> int | None:
    if not _is(command, Opcode1.WAIT_REG):
        return None

    assert isinstance(command, Instruction)
    return _register_of(command)


def _port_read_into(commands: list[Command], register: int) -> int | None:
    for command in reversed(commands):
        if not _is(command, Opcode1.READ_PORT):
            continue

        assert isinstance(command, Instruction)
        port, target = command.operands[:2]
        if target == register and isinstance(port, int):
            return port

    return None


def _tracks_with_tables(sequence: Sequence) -> list[tuple[tuple[int, ...], _Code]]:
    positions = sequence.positions()
    found = []
    waiting: list[tuple[tuple[int, ...], Command]] = [((), sequence.labels[START])]
    while waiting:
        path, start = waiting.pop(0)
        code = _code_of(sequence, start, positions)
        if code.table is not None and len(path) == CATEGORY_DEPTH:
            found.append((path, code))

        if len(path) < CATEGORY_DEPTH:
            waiting += [((*path, index), child) for index, child in code.children]

    return found


def _code_of(sequence: Sequence, start: Command, positions: Mapping[Item, int]) -> _Code:
    commands = sequence.commands
    code = _Code()
    seen: set[int] = set()
    waiting = [positions[start]]
    while waiting:
        index = waiting.pop()
        while index < len(commands) and index not in seen:
            item = commands[index]
            if not isinstance(item, Command):
                break

            seen.add(index)
            code.commands.append(item)
            for target in references_of(item):
                if isinstance(target, JumpTable):
                    code.table = code.table or target
                elif isinstance(target, Command):
                    if _opens(item):
                        assert isinstance(item, Instruction)
                        child = item.operands[0]
                        assert isinstance(child, int)
                        code.children.append((child & 0x0F, target))
                    else:
                        waiting.append(positions[target])

            if ends_flow(item, sequence.dialect):
                break

            index += 1

    return code


def _opens(item: Command) -> bool:
    return isinstance(item, Instruction) and item.opcode == Opcode1.OPEN_TRACK
