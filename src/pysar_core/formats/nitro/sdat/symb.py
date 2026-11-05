"""Read and write Nintendo DS archive name tables.

read_symb() resolves names and sequence-archive subnames from SYMB offsets. write_symb() rebuilds their tables.
Absent names retain their table positions as None.
"""

from dataclasses import dataclass, field

from pysar_core.binary import BinaryReader, BinaryWriter
from pysar_core.binary.structs import Count, Reserved, Struct, offset_of, size_of, u32
from pysar_core.errors import UnsupportedError, WriteError
from pysar_core.formats.nitro.common import BLOCK_ALIGNMENT, BLOCK_HEADER_SIZE, read_block, write_block

NO_NAME = 0
NO_TABLE = 0
NAME_OFFSET_SIZE = 4


class _Symbol(Struct, size=0x38):
    seq_offset: u32 = 0
    seq_arc_offset: u32 = 0
    bank_offset: u32 = 0
    wave_arc_offset: u32 = 0
    player_offset: u32 = 0
    group_offset: u32 = 0
    strm_player_offset: u32 = 0
    strm_offset: u32 = 0
    padding = Reserved(24)


class _OffsetTable(Struct):
    count = Count(u32, "offset")
    offset: list[u32] = field(default_factory=list)


class _SeqArcOffset(Struct, size=0x08):
    symbol: u32 = NO_NAME
    table: u32 = NO_TABLE


class _SeqArcOffsetTable(Struct):
    count = Count(u32, "offset")
    offset: list[_SeqArcOffset] = field(default_factory=list)


_Table = _OffsetTable | _SeqArcOffsetTable


@dataclass(slots=True)
class SeqArcSymbol:
    name: str | None = None
    sequences: list[str | None] | None = field(default_factory=list)


@dataclass(slots=True)
class Symbols:
    sequences: list[str | None] = field(default_factory=list)
    sequence_archives: list[SeqArcSymbol] = field(default_factory=list)
    banks: list[str | None] = field(default_factory=list)
    wave_archives: list[str | None] = field(default_factory=list)
    players: list[str | None] = field(default_factory=list)
    groups: list[str | None] = field(default_factory=list)
    stream_players: list[str | None] = field(default_factory=list)
    streams: list[str | None] = field(default_factory=list)

    def later_kinds(self) -> list[list[str | None]]:
        return [self.banks, self.wave_archives, self.players, self.groups, self.stream_players, self.streams]


def read_symb(reader: BinaryReader, block: int) -> Symbols:
    read_block(reader, block, "SYMB")
    symbol = _Symbol.read(reader, block + BLOCK_HEADER_SIZE)

    def names(table: int) -> list[str | None]:
        if table == NO_TABLE:
            raise UnsupportedError("sdats without a table of names for every kind aren't supported", offset=block)

        offsets = _OffsetTable.read(reader, block + table).offset
        return [_name(reader, block, offset) for offset in offsets]

    archives = _SeqArcOffsetTable.read(reader, block + symbol.seq_arc_offset)
    sequence_archives = [
        SeqArcSymbol(_name(reader, block, entry.symbol), None if entry.table == NO_TABLE else names(entry.table))
        for entry in archives.offset
    ]

    return Symbols(
        names(symbol.seq_offset),
        sequence_archives,
        names(symbol.bank_offset),
        names(symbol.wave_arc_offset),
        names(symbol.player_offset),
        names(symbol.group_offset),
        names(symbol.strm_player_offset),
        names(symbol.strm_offset),
    )


def _name(reader: BinaryReader, block: int, offset: int) -> str | None:
    if offset == NO_NAME:
        return None

    return reader.cstring_at(block + offset)


def write_symb(writer: BinaryWriter, symbols: Symbols) -> int:
    with write_block(writer, "SYMB", BLOCK_ALIGNMENT) as block:
        start = writer.pos - block.offset + size_of(_Symbol)
        symbol, tables, names = _layout(symbols, start)
        symbol.write(writer)
        for table in tables:
            table.write(writer)

        for name in names.names:
            writer.cstring(name)

        size = writer.pos - block.offset

    return size


class _Names:
    def __init__(self, start: int) -> None:
        self.names: list[str] = []
        self.end = start

    def add(self, name: str | None) -> int:
        if name is None:
            return NO_NAME

        if not name.isascii():
            raise WriteError(f"the name {name!r} isn't ASCII, as SDATs need")

        offset = self.end
        self.names.append(name)
        self.end += len(name) + 1
        return offset

    def table(self, names: list[str | None]) -> _OffsetTable:
        return _OffsetTable([self.add(name) for name in names])


def _layout(symbols: Symbols, start: int) -> tuple[_Symbol, list[_Table], _Names]:
    archives = symbols.sequence_archives
    sequence_lists = [archive.sequences for archive in archives if archive.sequences is not None]
    name_lists = [symbols.sequences, *sequence_lists, *symbols.later_kinds()]
    tables_size = sum(_table_size(len(names), NAME_OFFSET_SIZE) for names in name_lists)
    tables_size += _table_size(len(archives), size_of(_SeqArcOffset))
    names = _Names(start + tables_size)

    sequence_table = names.table(symbols.sequences)
    entries = []

    sequence_tables: list[tuple[_SeqArcOffset, _OffsetTable]] = []
    for archive in archives:
        entry = _SeqArcOffset(names.add(archive.name))
        entries.append(entry)
        if archive.sequences is not None:
            sequence_tables.append((entry, names.table(archive.sequences)))

    archive_table = _SeqArcOffsetTable(entries)
    later_tables = [names.table(kind) for kind in symbols.later_kinds()]
    tables: list[_Table] = [sequence_table, archive_table]
    tables += [table for _, table in sequence_tables]
    tables += later_tables
    offsets = _offsets(tables, start)

    later = len(tables) - len(later_tables)
    for (entry, _), offset in zip(sequence_tables, offsets[2:later], strict=True):
        entry.table = offset

    symbol = _Symbol(offsets[0], offsets[1], *offsets[later:])
    return symbol, tables, names


def _table_size(count: int, entry_size: int) -> int:
    return offset_of(_OffsetTable, "offset") + count * entry_size


def _offsets(tables: list[_Table], start: int) -> list[int]:
    offsets = []
    position = start
    for table in tables:
        offsets.append(position)
        entry_size = NAME_OFFSET_SIZE
        if isinstance(table, _SeqArcOffsetTable):
            entry_size = size_of(_SeqArcOffset)

        position += _table_size(len(table.offset), entry_size)

    return offsets
