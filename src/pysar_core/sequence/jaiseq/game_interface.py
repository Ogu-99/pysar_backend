"""Find JaiSeq ports and game callbacks used by reachable tracks.

game_interface() follows the child-track tree and reports the ports read or written by each path.
Port numbers combine the track path with the local port index for playback settings and editor displays.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import ClassVar

from pysar_core.sequence.commands import Command
from pysar_core.sequence.game_interface import GameInterface, listed, numbered
from pysar_core.sequence.jaiseq.bytecode import Sequence
from pysar_core.sequence.jaiseq.commands import Instruction, Item, Register
from pysar_core.sequence.jaiseq.dialect import JaiDialect
from pysar_core.sequence.jaiseq.flow import Path, follow
from pysar_core.sequence.jaiseq.registers import PORT_REGISTERS
from pysar_core.sequence.jaiseq.tracks import CHILD_BITS, PORTS, track_number

PORT_BITS = 4
PORT_MASK = (1 << PORT_BITS) - 1
CHILD_MASK = (1 << CHILD_BITS) - 1
FIRST_PORT = PORT_REGISTERS.start

_READS_OWN = {"read_port": 0, "check_port_import": 0}
_READS_PARENT = {"parent_read_port": 0}
_READS_CHILD = {"child_read_port": 0}
_WRITES_OWN = {"write_port": 0}
_WRITES_PARENT = {"parent_write_port": 0}
_WRITES_CHILD = {"child_write_port": 0}
_WRITTEN_REGISTERS = {
    "reg_load": 0,
    "reg": 1,
    "reg_i": 1,
    "reg_uni": 1,
    "reg_tbl_load": 1,
    "read_port": 1,
    "parent_read_port": 1,
    "child_read_port": 1,
    "reg_op": 1,
    "reg_table": 1,
}
JAUDIO1_REGISTER_COMMANDS = "reg_"
SYNC_CPU = "sync_cpu"


@dataclass(frozen=True, slots=True)
class JaiGameInterface(GameInterface):
    CALL: ClassVar[str] = SYNC_CPU

    def reserved(self, flags: int) -> frozenset[int]:
        return self.tracks

    def tracks_text(self, tracks: Iterable[int]) -> str:
        return _numbered("track", tracks)

    def values_text(self, values: Iterable[int]) -> str:
        by_track: dict[int, list[int]] = {}
        for value in sorted(values):
            by_track.setdefault(value >> PORT_BITS, []).append(value & PORT_MASK)

        parts = [f"{numbered('port', ports)} of track {_track_name(track)}" for track, ports in by_track.items()]
        return listed(parts) if parts else "no ports"


def port_number(track: int, port: int) -> int:
    return track << PORT_BITS | port


def game_interface(
    sequence: Sequence, start: str | Command, positions: Mapping[Item, int] | None = None
) -> JaiGameInterface:
    followed = follow(sequence, start, positions)
    ports = _Ports()
    calls_game = False
    commands = sequence.commands
    for path, places in followed.paths.items():
        for place in places:
            command = commands[place]
            if not isinstance(command, Instruction):
                continue

            name = sequence.dialect.info(command.opcode).name
            calls_game = calls_game or name == SYNC_CPU
            ports.note(path, name, command, _written(name, sequence.dialect))

    tracks = frozenset(track_number(path) for path in followed.paths)
    return JaiGameInterface(tracks, ports.reads(), ports.writes(), calls_game)


@dataclass(slots=True)
class _Ports:
    imported: dict[Path, set[int]] = field(default_factory=dict)
    written_in: dict[Path, set[int]] = field(default_factory=dict)
    exported: dict[Path, set[int]] = field(default_factory=dict)
    read_out: dict[Path, set[int]] = field(default_factory=dict)

    def note(self, path: Path, name: str, command: Instruction, written: int | None) -> None:
        operands = command.operands
        for operand in operands:
            if isinstance(operand, Register) and operand.number in PORT_REGISTERS:
                _add(self.imported, path, operand.number - FIRST_PORT)

        if written is not None and written < len(operands):
            number = operands[written]
            if isinstance(number, int) and number in PORT_REGISTERS:
                _add(self.written_in, path, number - FIRST_PORT)

        self._own(path, name, operands)
        self._others(path, name, operands)

    def _own(self, path: Path, name: str, operands: tuple[object, ...]) -> None:
        if name in _READS_OWN:
            port = _port(operands, _READS_OWN[name])
            if port is not None:
                _add(self.imported, path, port)
        elif name in _WRITES_OWN:
            port = _port(operands, _WRITES_OWN[name])
            if port is not None:
                _add(self.exported, path, port)

    def _others(self, path: Path, name: str, operands: tuple[object, ...]) -> None:
        tables = ((_READS_PARENT, _READS_CHILD, self.read_out), (_WRITES_PARENT, _WRITES_CHILD, self.written_in))
        for parents, children, found in tables:
            if name in parents and path:
                port = _port(operands, parents[name])
                if port is not None:
                    _add(found, path[:-1], port & PORT_MASK)
            elif name in children:
                byte = _port(operands, children[name], with_child=True)
                if byte is not None:
                    child = byte >> PORT_BITS & CHILD_MASK
                    _add(found, (*path, child), byte & PORT_MASK)

    def reads(self) -> frozenset[int]:
        return _numbers(self.imported, self.written_in)

    def writes(self) -> frozenset[int]:
        return _numbers(self.exported, self.read_out)


def _written(name: str, dialect: JaiDialect) -> int | None:
    written = _WRITTEN_REGISTERS.get(name)
    family = dialect.generation == 1 and name.startswith(JAUDIO1_REGISTER_COMMANDS)
    if written is None and family:
        return 0

    return written


def _port(operands: tuple[object, ...], index: int, *, with_child: bool = False) -> int | None:
    operand = operands[index] if index < len(operands) else None
    if not isinstance(operand, int):
        return None

    highest = 0xFF if with_child else PORTS - 1
    return operand if operand <= highest else None


def _add(found: dict[Path, set[int]], path: Path, port: int) -> None:
    found.setdefault(path, set()).add(port)


def _numbers(sides: dict[Path, set[int]], others: dict[Path, set[int]]) -> frozenset[int]:
    return frozenset(
        port_number(track_number(path), port)
        for path, ports in sides.items()
        for port in ports - others.get(path, set())
    )


def _track_name(track: int) -> str:
    return f"0x{track:02X}"


def _numbered(what: str, numbers: Iterable[int]) -> str:
    names = [_track_name(number) for number in sorted(numbers)]
    if len(names) == 1:
        return f"{what} {names[0]}"

    return f"{what}s {listed(names)}"
