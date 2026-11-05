"""Decode JaiSeq command graphs and preserve their byte layout.

decode() follows entry points and discovers referenced commands or tables. encode() writes a graph with resolved
addresses. Raw data preserves unsupported layouts. Cached layouts assume their sequence is unchanged.
"""

import weakref
from collections.abc import Mapping
from dataclasses import dataclass, field

from pysar_core.binary import BinaryWriter, Buffer
from pysar_core.errors import FormatError, PysarCoreError, UnsupportedError, WriteError
from pysar_core.platform import ByteOrder
from pysar_core.sequence.commands import Command, Data
from pysar_core.sequence.jaiseq.commands import Condition, Instruction, Item, JumpTable
from pysar_core.sequence.jaiseq.dialect import JAUDIO2, Flow, JaiDialect, Points
from pysar_core.sequence.jaiseq.stored import BYTE_ORDER, MAX_OFFSET, OFFSET_SIZE, CommandWriter, Found, read_command


@dataclass(slots=True, weakref_slot=True)
class Sequence:
    commands: list[Item] = field(default_factory=list)
    labels: dict[str, Command] = field(default_factory=dict)
    dialect: JaiDialect = JAUDIO2

    def positions(self) -> dict[Item, int]:
        return {item: index for index, item in enumerate(self.commands)}


def ends_flow(command: Command, dialect: JaiDialect = JAUDIO2) -> bool:
    if not isinstance(command, Instruction):
        return False

    info = dialect.info(command.opcode)
    if info.flow is Flow.ENDS_IF_ALWAYS and info.condition is not None:
        condition = command.operands[info.condition]
        if not isinstance(condition, int):
            return False

        return condition & dialect.condition_mask == Condition.ALWAYS

    return info.flow is Flow.ENDS


def references_of(item: Item) -> list[Item]:
    if isinstance(item, JumpTable):
        return list(item.targets)

    if isinstance(item, Instruction):
        return [operand for operand in item.operands if isinstance(operand, Command | Data | JumpTable)]

    return []


def decode(
    data: Buffer,
    labels: Mapping[str, int],
    dialect: JaiDialect = JAUDIO2,
    *,
    table_sizes: Mapping[int, int] | None = None,
) -> Sequence:
    return decode_placed(data, labels, dialect, table_sizes=table_sizes)[0]


def decode_placed(
    data: Buffer,
    labels: Mapping[str, int],
    dialect: JaiDialect = JAUDIO2,
    *,
    table_sizes: Mapping[int, int] | None = None,
) -> tuple[Sequence, list[int]]:
    decoder = _Decoder(data, dialect, table_sizes or {})
    decoder.follow_labels(labels)
    while (table := decoder.unresolved_table()) is not None:
        decoder.resolve_table(table)
        decoder.follow_jumps()

    decoder.trim_tables()
    sequence, offsets = decoder.sequence(labels, tables=True)

    # Preserve stored encodings so decoded offsets remain valid until the graph is edited.
    _keep(sequence, (bytes(decoder.view), dict(labels), offsets))
    return sequence, offsets


def decode_to_tables(
    data: Buffer, labels: Mapping[str, int], dialect: JaiDialect = JAUDIO2
) -> tuple[Sequence, dict[JumpTable, int]]:
    decoder = _Decoder(data, dialect, {})
    decoder.follow_labels(labels)
    sequence, _ = decoder.sequence(labels, tables=False)
    return sequence, {table.table: offset for offset, table in decoder.tables.items()}


@dataclass(slots=True)
class _Table:
    table: JumpTable = field(default_factory=JumpTable)
    offsets: list[int] = field(default_factory=list)
    resolved: bool = False


class _Decoder:
    def __init__(self, data: Buffer, dialect: JaiDialect, sizes: Mapping[int, int]) -> None:
        self.view = memoryview(data).cast("B")
        self.dialect = dialect
        self.sizes = sizes
        self.found: dict[int, Found] = {}
        self.is_start = bytearray(len(self.view))
        self.waiting: list[tuple[int, int]] = []
        self.broken: set[int] = set()
        self.tables: dict[int, _Table] = {}
        # Data references prevent their payloads from being decoded as unreachable commands.
        self.data_offsets: set[int] = set()
        self.vectors: dict[int, int] = {}
        self.vector_data: set[int] = set()
        self.jump_tables: set[int] = set()

    def follow_labels(self, labels: Mapping[str, int]) -> None:
        for offset in labels.values():
            self.follow(offset)

        self.follow_jumps()

    def sequence(self, labels: Mapping[str, int], *, tables: bool) -> tuple[Sequence, list[int]]:
        self.break_data_references()
        items = self.in_order(tables=tables)
        self.link(items)

        named = {name: self.command_at(offset) for name, offset in labels.items()}
        offsets = sorted(items)
        sequence = Sequence([items[offset] for offset in offsets], named, self.dialect)

        return sequence, offsets

    def follow(self, start: int) -> None:
        offset = start
        while offset not in self.found:
            if not 0 <= offset < len(self.view):
                if offset == start:
                    raise FormatError(
                        f"jump or label offset {offset:#x} is outside sequence data of {len(self.view)} bytes",
                        offset=offset,
                    )

                raise FormatError(f"command offset {offset:#x} is past the end of the sequence data", offset=offset)

            found = self.found[offset] = self._decode(offset)
            self.is_start[offset] = 1
            for _, points, address in found.addresses:
                if points is Points.CODE:
                    self.waiting.append((offset, address))
                elif points is Points.JUMP_TABLE:
                    self.tables.setdefault(address, _Table())
                    entries = self._fixed_entries(found.command)
                    if entries is None:
                        self.jump_tables.add(address)
                    elif address not in self.vector_data:
                        self.vectors[address] = entries
                else:
                    self.data_offsets.add(address)

            if ends_flow(found.command, self.dialect):
                break

            offset = found.end

    def _fixed_entries(self, command: Command) -> int | None:
        if not isinstance(command, Instruction):
            return None

        return self.dialect.info(command.opcode).entries

    def follow_jumps(self) -> None:
        while self.waiting:
            jump, target = self.waiting.pop()
            if self._inside_command(target):
                self.broken.add(jump)
            else:
                self.follow(target)

    def unresolved_table(self) -> int | None:
        pending = [offset for offset, table in self.tables.items() if not table.resolved]
        return min(pending, default=None)

    def resolve_table(self, start: int) -> None:
        table = self.tables[start]
        table.resolved = True
        if not 0 <= start < len(self.view):
            raise FormatError(f"jump table offset {start:#x} is outside the sequence data", offset=start)

        vectors = self._only_vectors(start)
        if start in self.found or self._inside_command(start):
            if vectors:
                self._demote(start)
                return

            raise UnsupportedError(f"jump table at {start:#x} overlaps command bytes", offset=start)

        size = self.sizes.get(start)
        if size is None and vectors:
            size = self.vectors[start]
            if not self._plausible(start, size):
                self._demote(start)
                return

        if size is not None:
            self._resolve_sized(table, start, size)
            return

        position = start
        while position + OFFSET_SIZE <= self._next_start(start):
            target = self._u24(position)
            # An unsized table must contain at least one target.
            end = position + OFFSET_SIZE if position == start else None
            if not self._leads_to_code(target, start, end):
                break

            table.offsets.append(target)
            self.follow(target)
            self.follow_jumps()
            position += OFFSET_SIZE

    def _only_vectors(self, start: int) -> bool:
        return start in self.vectors and start not in self.jump_tables

    def _plausible(self, start: int, size: int) -> bool:
        end = start + OFFSET_SIZE * size
        if end > len(self.view):
            return False

        targets = [self._u24(position) for position in range(start, end, OFFSET_SIZE)]
        return all(0 <= target < len(self.view) and not self._inside_command(target) for target in targets)

    def _demote(self, start: int) -> None:
        del self.tables[start]
        del self.vectors[start]
        self.vector_data.add(start)
        self.data_offsets.add(start)

    def _resolve_sized(self, table: _Table, start: int, size: int) -> None:
        end = start + OFFSET_SIZE * size
        if end > len(self.view):
            raise FormatError(f"jump table at {start:#x} extends past the sequence data", offset=start)

        table.offsets = [self._u24(position) for position in range(start, end, OFFSET_SIZE)]

        for target in table.offsets:
            if self._inside_command(target):
                raise UnsupportedError(f"jump table at {start:#x} has a target inside a command", offset=start)

            self.follow(target)
            self.follow_jumps()

    def trim_tables(self) -> None:
        for start, table in self.tables.items():
            if start in self.sizes or self._only_vectors(start):
                continue

            count = (self._next_start(start) - start) // OFFSET_SIZE
            del table.offsets[count:]

    def in_order(self, *, tables: bool = True) -> dict[int, Item]:
        items: dict[int, Item] = {}
        position = 0
        starts = self.found.keys() | self.tables.keys() if tables else self.found.keys()
        for offset in sorted(starts):
            if offset < position:
                raise FormatError(f"jump or label offset {offset:#x} falls inside a command", offset=offset)

            if offset in self.found and offset in self.tables:
                raise UnsupportedError(f"jump table at {offset:#x} overlaps command bytes", offset=offset)

            self._add_data(items, position, offset)
            item, position = self._item_at(offset)
            items[offset] = item

        self._add_data(items, position, len(self.view))
        return items

    def link(self, items: Mapping[int, Item]) -> None:
        for offset, found in self.found.items():
            if offset in self.broken or not found.addresses:
                continue

            command = found.command
            assert isinstance(command, Instruction)
            operands = list(command.operands)
            for index, points, address in found.addresses:
                operands[index] = self._target(items, points, address)

            command.operands = tuple(operands)

        for table in self.tables.values():
            table.table.targets = [self.command_at(target) for target in table.offsets]

    def command_at(self, offset: int) -> Command:
        if offset not in self.found:
            raise FormatError(f"jump or label offset {offset:#x} does not start a command", offset=offset)

        if offset in self.broken:
            raise FormatError(
                f"jump or label offset {offset:#x} names raw data with an unresolved reference", offset=offset
            )

        return self.found[offset].command

    def _target(self, items: Mapping[int, Item], points: Points, offset: int) -> Item:
        if points is Points.CODE:
            return self.command_at(offset)

        if points is Points.JUMP_TABLE and offset not in self.vector_data:
            return self.tables[offset].table

        if not 0 <= offset < len(self.view):
            raise FormatError(f"data reference {offset:#x} is outside the sequence data", offset=offset)

        item = items.get(offset)
        if item is None:
            raise UnsupportedError(f"data reference {offset:#x} falls inside a command or table", offset=offset)

        return item

    def _decode(self, offset: int) -> Found:
        return read_command(self.view, offset, self.dialect)

    def _u24(self, offset: int) -> int:
        return int.from_bytes(self.view[offset : offset + OFFSET_SIZE], BYTE_ORDER)

    def break_data_references(self) -> None:
        tables = [(start, start + OFFSET_SIZE * len(table.offsets)) for start, table in self.tables.items()]
        for offset, found in self.found.items():
            for _, points, address in found.addresses:
                data = points is Points.DATA or address in self.vector_data
                inside = self._inside_command(address) or any(start < address < end for start, end in tables)
                if data and inside:
                    self.broken.add(offset)

    def _inside_command(self, offset: int) -> bool:
        if not 0 < offset < len(self.view) or self.is_start[offset]:
            return False

        before = self.is_start.rfind(1, 0, offset)
        return before >= 0 and self.found[before].end > offset

    def _next_start(self, offset: int) -> int:
        known = self.is_start.find(1, max(offset + 1, 0))
        if known < 0:
            known = len(self.view)

        others = self.tables.keys() | self.data_offsets
        return min([known, *(start for start in others if start > offset)])

    def _leads_to_code(self, target: int, table: int, end: int | None = None) -> bool:
        if target in self.found:
            return target not in self.broken

        offset = target
        limit = self._next_start(table) if end is None else end
        try:
            while offset not in self.found:
                in_table = table <= offset < limit
                if in_table or not 0 <= offset < len(self.view):
                    return False

                if self._inside_command(offset):
                    return False

                found = self._decode(offset)
                if self.is_start.find(1, offset + 1, found.end) >= 0:
                    return False

                if ends_flow(found.command, self.dialect):
                    return True

                offset = found.end
        except PysarCoreError:
            return False

        return True

    def _item_at(self, offset: int) -> tuple[Item, int]:
        found = self.found.get(offset)
        if found is None:
            table = self.tables[offset]
            return table.table, offset + OFFSET_SIZE * len(table.offsets)

        if offset in self.broken:
            return Data(bytes(self.view[offset : found.end])), found.end

        return found.command, found.end

    def _add_data(self, items: dict[int, Item], start: int, stop: int) -> None:
        splits = sorted(offset for offset in self.data_offsets if start < offset < stop)
        for piece_start, piece_stop in zip([start, *splits], [*splits, stop], strict=True):
            if piece_start < piece_stop:
                items[piece_start] = Data(bytes(self.view[piece_start:piece_stop]))


def encode(sequence: Sequence) -> tuple[bytes, dict[str, int]]:
    encoder = _Encoder(sequence.commands, sequence.dialect)
    labels = sequence.labels.items()
    label_offsets = {name: encoder.offset_of(command) for name, command in labels}
    return encoder.writer.getvalue(), label_offsets


def command_offsets(sequence: Sequence) -> list[int]:
    return _Encoder(sequence.commands, sequence.dialect).offsets


def layout(sequence: Sequence) -> tuple[bytes, dict[str, int], list[int]]:
    encoder = _Encoder(sequence.commands, sequence.dialect)
    labels = sequence.labels.items()
    label_offsets = {name: encoder.offset_of(command) for name, command in labels}
    return encoder.writer.getvalue(), label_offsets, encoder.offsets


Layout = tuple[bytes, dict[str, int], list[int]]
_kept: "dict[int, tuple[weakref.ref[Sequence], Layout, int, int]]" = {}


def kept_layout(sequence: Sequence) -> Layout:
    found = known_layout(sequence)
    if found is not None:
        return found

    made = layout(sequence)
    _keep(sequence, made)
    return made


def known_layout(sequence: Sequence) -> Layout | None:
    found = _kept.get(id(sequence))
    if found is None or found[0]() is not sequence:
        return None

    _, laid_out, items, count = found
    if items != id(sequence.commands) or count != len(sequence.commands):
        return None

    return laid_out


def _keep(sequence: Sequence, laid_out: Layout) -> None:
    key = id(sequence)

    def forget(reference: "weakref.ref[Sequence]") -> None:
        entry = _kept.get(key)
        if entry is not None and entry[0] is reference:
            del _kept[key]

    reference = weakref.ref(sequence, forget)
    _kept[key] = (reference, laid_out, id(sequence.commands), len(sequence.commands))


_places: "dict[int, tuple[weakref.ref[Sequence], dict[Item, int], int, int]]" = {}


def kept_positions(sequence: Sequence) -> dict[Item, int]:
    key = id(sequence)
    found = _places.get(key)
    if found is not None and found[0]() is sequence:
        _, places, items, count = found
        if items == id(sequence.commands) and count == len(sequence.commands):
            return places

    def forget(reference: "weakref.ref[Sequence]") -> None:
        entry = _places.get(key)
        if entry is not None and entry[0] is reference:
            del _places[key]

    places = sequence.positions()
    reference = weakref.ref(sequence, forget)
    _places[key] = (reference, places, id(sequence.commands), len(sequence.commands))
    return places


def encode_command(command: Command, dialect: JaiDialect = JAUDIO2) -> bytes:
    if references_of(command):
        raise WriteError("cannot encode an address-bearing command without its sequence")

    return _Encoder([command], dialect).writer.getvalue()


class _Encoder:
    def __init__(self, items: list[Item], dialect: JaiDialect) -> None:
        self.writer = BinaryWriter(ByteOrder.BIG)
        self.offsets: list[int] = []
        self._offsets_by_item: dict[Item, int] = {}
        self._fixups: list[tuple[int, Item]] = []
        writer = dialect.writer or CommandWriter
        commands = writer(self.writer, dialect, self._write_offset)

        for item in items:
            if item in self._offsets_by_item:
                raise WriteError("sequence contains the same item object more than once")

            self.offsets.append(self.writer.pos)
            self._offsets_by_item[item] = self.writer.pos
            if isinstance(item, Data):
                self.writer.write(item.data)
            elif isinstance(item, JumpTable):
                for target in item.targets:
                    self._write_offset(target)
            else:
                commands.write(item)

        for position, pointed in self._fixups:
            offset = self.offset_of(pointed).to_bytes(OFFSET_SIZE, BYTE_ORDER)
            self.writer.write_at(position, offset)

    def offset_of(self, item: Item) -> int:
        if item not in self._offsets_by_item:
            raise WriteError("offset or label target is absent from the sequence")

        offset = self._offsets_by_item[item]
        if offset > MAX_OFFSET:
            raise WriteError(f"sequence offset {offset:#x} exceeds the {OFFSET_SIZE}-byte address range")

        return offset

    def _write_offset(self, item: Item) -> None:
        self._fixups.append((self.writer.pos, item))
        self.writer.zeros(OFFSET_SIZE)
