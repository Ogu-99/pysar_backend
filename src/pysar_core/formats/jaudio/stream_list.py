"""Read and write JAudio stream ID lists.

read() exposes stream identifiers from the supported list format. write() serializes the stored order.
The archive adapter connects these entries to stream paths and sound-table records.
"""

from dataclasses import dataclass, field
from typing import Annotated

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, align_up
from pysar_core.binary.structs import Reserved, Struct, size_of, u32
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats.jaudio.afc import AfcHeader
from pysar_core.formats.jaudio.common import ALIGNMENT, OFFSET_SIZE, FixedName, encode_name
from pysar_core.platform import ByteOrder


class StreamListHeader(Struct, size=0x10):
    count: u32 = 0
    padding = Reserved(12)


class StreamEntry(Struct, size=0x30):
    name: Annotated[str, FixedName(16)] = ""
    header: AfcHeader = field(default_factory=AfcHeader)


HEADER_SIZE = size_of(StreamListHeader)
ENTRY_SIZE = size_of(StreamEntry)


@dataclass(slots=True)
class StreamList:
    streams: list[StreamEntry] = field(default_factory=list)
    named: bool = False


NAME_OFFSET_SIZE = 2
NAME_ENCODING = "ascii"


def read(data: Buffer) -> StreamList:
    reader = BinaryReader(data, ByteOrder.BIG)
    if _names_only(reader):
        return _read_named(reader)

    count = StreamListHeader.read(reader, 0).count
    end = HEADER_SIZE + count * ENTRY_SIZE
    if end > reader.size:
        raise FormatError(f"the stream list has {count} streams, but room for fewer", code="truncated")

    streams = [StreamEntry.read(reader, HEADER_SIZE + index * ENTRY_SIZE) for index in range(count)]
    padding = reader.view_at(end, reader.size - end)
    if reader.size != align_up(end, ALIGNMENT) or any(padding):
        raise UnsupportedError(
            "stream lists with data after their streams aren't supported", offset=end, code="bad-layout"
        )

    return StreamList(streams)


def _names_only(reader: BinaryReader) -> bool:
    if reader.size < HEADER_SIZE:
        return False

    count = reader.u32_at(0)
    (first,) = reader.unpack_at(OFFSET_SIZE, "H")
    return count > 0 and first == OFFSET_SIZE + NAME_OFFSET_SIZE * count


def _read_named(reader: BinaryReader) -> StreamList:
    count = reader.u32_at(0)
    offsets = reader.unpack_records_at(OFFSET_SIZE, "H", count)
    position = OFFSET_SIZE + NAME_OFFSET_SIZE * count
    streams = []
    for (offset,) in offsets:
        if offset != position:
            raise UnsupportedError(
                "stream lists whose names aren't in order aren't supported", offset=offset, code="bad-layout"
            )

        name = reader.cstring_at(offset, NAME_ENCODING)
        streams.append(StreamEntry(name))
        position += len(name.encode(NAME_ENCODING)) + 1

    padding = reader.view_at(position, reader.size - position)
    if reader.size != align_up(position, ALIGNMENT) or any(padding):
        raise UnsupportedError(
            "stream lists with data after their streams aren't supported", offset=position, code="bad-layout"
        )

    return StreamList(streams, named=True)


def write(stream_list: StreamList) -> bytes:
    writer = BinaryWriter(ByteOrder.BIG)
    if stream_list.named:
        _write_named(writer, stream_list)
        return writer.getvalue()

    StreamListHeader(len(stream_list.streams)).write(writer)
    for stream in stream_list.streams:
        stream.write(writer)

    writer.align(ALIGNMENT)
    return writer.getvalue()


def _write_named(writer: BinaryWriter, stream_list: StreamList) -> None:
    names = [encode_name(stream.name) for stream in stream_list.streams]
    writer.u32(len(names))
    position = OFFSET_SIZE + NAME_OFFSET_SIZE * len(names)
    for name in names:
        if position > 0xFFFF:
            raise WriteError("a stream list's names take at most 64 KiB")

        writer.pack("H", position)
        position += len(name) + 1

    for name in names:
        writer.write(name + b"\0")

    writer.align(ALIGNMENT)
