"""Read and write JAudio sequence collections.

read() exposes grouped sequence entry offsets and shared code. with_code() replaces code while preserving the group
tables. Offsets in the stored tables occupy 24 bits.
"""

import struct
from dataclasses import dataclass, field

from pysar_core.binary import BinaryReader, Buffer, align_up
from pysar_core.errors import FormatError, WriteError
from pysar_core.formats.jaudio.common import ALIGNMENT, OFFSET_SIZE
from pysar_core.platform import ByteOrder

MAGIC = b"SC"
HEADER_FORMAT = "2sHI"
HEADER_SIZE = struct.calcsize(">" + HEADER_FORMAT)
PLACE_ALIGNMENT = 4
MAX_OFFSET = 0xFFFFFF


@dataclass(slots=True)
class Bsc:
    data: bytes | memoryview
    groups: list[list[int]] = field(default_factory=list)
    size: int = 0


def is_bsc(data: Buffer) -> bool:
    return bytes(data[: len(MAGIC)]) == MAGIC


def read(data: Buffer) -> Bsc:
    if not is_bsc(data):
        raise FormatError("not an SE collection", code="bad-magic", where="the file header")

    reader = BinaryReader(data, ByteOrder.BIG)
    _, count, size = reader.unpack_at(0, HEADER_FORMAT)
    if size < HEADER_SIZE + OFFSET_SIZE * count:
        raise FormatError("the SE collection's size does not include its group table", code="bad-count")

    if size > reader.size:
        raise FormatError(f"the SE collection reports size {size}, but has {reader.size}", code="truncated")

    bsc = Bsc(memoryview(data), size=size)
    tables = reader.unpack_records_at(HEADER_SIZE, "I", count)
    for (table,) in tables:
        bsc.groups.append(_read_table(reader, table, size))

    return bsc


def _read_table(reader: BinaryReader, offset: int, size: int) -> list[int]:
    count = reader.u32_at(offset)
    records = reader.unpack_records_at(offset + OFFSET_SIZE, "I", count)
    starts = [start for (start,) in records]
    end = offset + OFFSET_SIZE * (count + 1)
    if end > size or any(start >= size for start in starts):
        raise FormatError("a table of the SE collection points past its end", offset=offset, code="bad-offset")

    return starts


def write(bsc: Bsc) -> bytes:
    stored = read(bsc.data)
    if len(bsc.groups) != len(stored.groups):
        raise WriteError(f"se collections keep their {len(stored.groups)} groups, they can't have {len(bsc.groups)}")

    shapes = [len(group) for group in bsc.groups]
    if shapes != [len(group) for group in stored.groups]:
        return _laid_out(stored, code_end(stored), bsc.groups)

    data = bytearray(bsc.data)
    order = ByteOrder.BIG.value
    struct.pack_into(order + HEADER_FORMAT, data, 0, MAGIC, len(shapes), bsc.size)
    for table, starts in zip(_table_offsets(stored), bsc.groups, strict=True):
        struct.pack_into(f"{order}I{len(starts)}I", data, table, len(starts), *starts)

    return bytes(data)


def code_end(bsc: Bsc) -> int:
    spans = sorted(
        (offset, offset + OFFSET_SIZE * (1 + len(starts)))
        for offset, starts in zip(_table_offsets(bsc), bsc.groups, strict=True)
    )
    end = bsc.size
    for start, stop in reversed(spans):
        if align_up(stop, PLACE_ALIGNMENT) < end and stop != end:
            break

        end = start

    return max(end, HEADER_SIZE + OFFSET_SIZE * len(bsc.groups))


def code_start(bsc: Bsc) -> int:
    return align_up(code_end(bsc), PLACE_ALIGNMENT)


def with_code(bsc: Bsc, code: Buffer, groups: list[list[int]] | None = None, *, at: int | None = None) -> Bsc:
    starts = bsc.groups if groups is None else groups
    if len(starts) != len(bsc.groups):
        raise WriteError(f"se collections keep their {len(bsc.groups)} groups, they can't have {len(starts)}")

    end = code_end(bsc)
    start = code_start(bsc) if at is None else at
    if at is not None and not HEADER_SIZE <= at <= end:
        raise WriteError(f"new code can't go at 0x{at:X}, outside the code")

    kept = min(end, start)
    head = bytes(bsc.data[:kept]).ljust(start, b"\0") + bytes(code)
    stored = Bsc(head, [list(group) for group in bsc.groups], len(head))
    return read(_laid_out(stored, len(head), starts))


def _laid_out(stored: Bsc, end: int, groups: list[list[int]]) -> bytes:
    data = bytearray(stored.data[:end])
    data += bytes(align_up(len(data), PLACE_ALIGNMENT) - len(data))
    offsets = []
    for starts in groups:
        offsets.append(len(data))
        data += struct.pack(f">I{len(starts)}I", len(starts), *starts)

    size = len(data)
    if size > MAX_OFFSET:
        raise WriteError("se collections hold at most 16 MiB")

    order = ByteOrder.BIG.value
    struct.pack_into(order + HEADER_FORMAT, data, 0, MAGIC, len(groups), size)
    struct.pack_into(f"{order}{len(offsets)}I", data, HEADER_SIZE, *offsets)
    data += bytes(align_up(size, ALIGNMENT) - size)
    return bytes(data)


def _table_offsets(bsc: Bsc) -> list[int]:
    reader = BinaryReader(bsc.data, ByteOrder.BIG)
    tables = reader.unpack_records_at(HEADER_SIZE, "I", len(bsc.groups))
    return [table for (table,) in tables]
