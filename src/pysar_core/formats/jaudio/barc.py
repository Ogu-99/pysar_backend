from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Annotated

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, align_up
from pysar_core.binary.structs import Reserved, Struct, size_of, u16, u32
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats.jaudio.common import ALIGNMENT, FixedName, Tag
from pysar_core.platform import ByteOrder

MAGIC = b"BARC----"
ARCHIVE_NAME = "JaiArcS.arc" # the default archive name
NO_ALIAS = 0xFFFF


#
# Structs
#


class BarcHeader(Struct, size=0x20):
    tag = Tag(MAGIC)
    padding = Reserved(4)
    count: u32 = 0
    archive_name: Annotated[str, FixedName(16)] = ARCHIVE_NAME


class BarcEntry(Struct, size=0x20):
    name: Annotated[str, FixedName(14)] = ""
    alias: u16 = NO_ALIAS
    unknown_0x10: u32 = 2
    unknown_0x14: u32 = 3
    offset: u32 = 0
    size: u32 = 0

    @property
    def is_alias(self) -> bool:
        return self.alias != NO_ALIAS


HEADER_SIZE = size_of(BarcHeader)
ENTRY_SIZE = size_of(BarcEntry)


@dataclass(slots=True)
class Barc:
    archive_name: str = ARCHIVE_NAME
    entries: list[BarcEntry] = field(default_factory=list)

    def real_index(self, index: int) -> int:
        seen = set()
        while self.entries[index].is_alias:
            if index in seen:
                raise FormatError(f"Entry {index} of the BARC is an alias of itself")

            seen.add(index)
            index = self.entries[index].alias
            if index >= len(self.entries):
                raise FormatError(f"The BARC has no entry {index} to alias")

        return index


def is_barc(data: Buffer) -> bool:
    return bytes(data[: len(MAGIC)]) == MAGIC


#
# Reading
#


def read(data: Buffer) -> Barc:
    if not is_barc(data):
        raise FormatError("Not a BARC: it doesn't start with BARC----")

    reader = BinaryReader(data, ByteOrder.BIG)
    header = BarcHeader.read(reader, 0)
    end = HEADER_SIZE + header.count * ENTRY_SIZE
    reader.check(0, end)
    barc = Barc(header.archive_name)
    for index in range(header.count):
        barc.entries.append(BarcEntry.read(reader, HEADER_SIZE + index * ENTRY_SIZE))

    padding = reader.view_at(end, reader.size - end)
    if reader.size != align_up(end, ALIGNMENT) or any(padding):
        raise UnsupportedError("BARCs with data after their entries aren't supported", offset=end)

    for index in range(len(barc.entries)):
        barc.real_index(index)

    return barc


def read_archive(barc: Barc, data: Buffer) -> list[memoryview | None]:
    reader = BinaryReader(data, ByteOrder.BIG)
    sequences: list[memoryview | None] = []
    position = 0
    for index, entry in enumerate(barc.entries):
        if entry.is_alias:
            _check_alias(barc, index)
            sequences.append(None)
            continue

        if entry.offset != position or entry.size % ALIGNMENT:
            raise UnsupportedError(f"Entry {index} of the BARC is mispositioned")

        reader.check(entry.offset, entry.size)
        sequences.append(reader.view_at(entry.offset, entry.size))
        position += entry.size

    if position != reader.size:
        raise UnsupportedError("Sequence archives with data after their sequences aren't supported", offset=position)

    return sequences


def _check_alias(barc: Barc, index: int) -> None:
    entry = barc.entries[index]
    real = barc.entries[barc.real_index(index)]
    if (entry.name, entry.offset, entry.size) != (real.name, real.offset, real.size):
        raise UnsupportedError(f"Entry {index} of the BARC is an alias which has it's own offset!")


def sequence_data(barc: Barc, data: Buffer, index: int) -> memoryview:
    entry = barc.entries[barc.real_index(index)]
    reader = BinaryReader(data, ByteOrder.BIG)
    reader.check(entry.offset, entry.size)
    return reader.view_at(entry.offset, entry.size)


#
# Writing
#


def write(barc: Barc) -> bytes:
    writer = BinaryWriter(ByteOrder.BIG)
    BarcHeader(len(barc.entries), barc.archive_name).write(writer)
    for entry in barc.entries:
        entry.write(writer)

    writer.align(ALIGNMENT)
    return writer.getvalue()


def pack(barc: Barc, sequences: Sequence[Buffer | None]) -> tuple[Barc, bytes]:
    if len(sequences) != len(barc.entries):
        raise WriteError(f"The BARC has {len(barc.entries)} entries, not {len(sequences)}")

    writer = BinaryWriter(ByteOrder.BIG)
    entries = []
    for index, (entry, data) in enumerate(zip(barc.entries, sequences, strict=True)):
        if entry.is_alias != (data is None):
            message = "needs no sequence" if entry.is_alias else "needs a sequence"
            raise WriteError(f"Entry {index} of the BARC {message}")

        if data is not None:
            start = writer.pos
            writer.write(data)
            writer.align(ALIGNMENT)
            entry = replace(entry, offset=start, size=writer.pos - start)

        entries.append(entry)

    placed = Barc(barc.archive_name, entries)
    for index, entry in enumerate(entries):
        if entry.is_alias:
            real = entries[placed.real_index(index)]
            entries[index] = replace(
                entry, name=real.name, offset=real.offset, size=real.size
            )

    return placed, writer.getvalue()
