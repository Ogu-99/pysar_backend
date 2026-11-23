"""Read and write JAudio stream-path tables.

read() resolves BSFT offsets to stream filenames. write() packs the supported path-table layout.
size_of() locates the end of a table embedded in a larger resource.
"""

from dataclasses import dataclass, field

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, align_up
from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.formats.jaudio.common import ALIGNMENT, OFFSET_SIZE, encode_name
from pysar_core.platform import ByteOrder

MAGIC = b"bsft"
HEADER_FORMAT = "4sI"
HEADER_SIZE = 8
PATH_ENCODING = "ascii"


@dataclass(slots=True)
class Bsft:
    paths: list[str] = field(default_factory=list)
    pool: list[str] = field(default_factory=list)


def is_bsft(data: Buffer) -> bool:
    return bytes(data[: len(MAGIC)]) == MAGIC


def size_of(data: Buffer) -> int:
    reader = _reader(data)
    offsets = _offsets(reader)
    end = HEADER_SIZE + OFFSET_SIZE * len(offsets)
    for offset in offsets:
        end = max(end, offset + len(_path(reader, offset).encode(PATH_ENCODING)) + 1)

    return end


def read(data: Buffer) -> Bsft:
    reader = _reader(data)
    offsets = _offsets(reader)
    stored: dict[int, str] = {}
    for offset in offsets:
        if offset not in stored:
            stored[offset] = _path(reader, offset)

    table = Bsft([stored[offset] for offset in offsets], [])
    position = HEADER_SIZE + OFFSET_SIZE * len(offsets)
    for offset in sorted(stored):
        path = stored[offset]
        if offset != position or path in table.pool:
            raise UnsupportedError(
                "tables of stream files laid out otherwise aren't supported", offset=offset, code="bad-layout"
            )

        table.pool.append(path)
        position += len(path.encode(PATH_ENCODING)) + 1

    padding = reader.view_at(position, reader.size - position)
    if reader.size not in (position, align_up(position, ALIGNMENT)) or any(padding):
        raise UnsupportedError("the stream path table has data after its names", code="bad-layout")

    return table


def write(table: Bsft) -> bytes:
    pool = [path for path in dict.fromkeys(table.pool) if path in table.paths]
    pool += [path for path in dict.fromkeys(table.paths) if path not in pool]
    writer = BinaryWriter(ByteOrder.BIG)
    writer.pack(HEADER_FORMAT, MAGIC, len(table.paths))
    position = HEADER_SIZE + OFFSET_SIZE * len(table.paths)
    offsets = {}
    for path in pool:
        offsets[path] = position
        position += len(encode_name(path)) + 1

    for path in table.paths:
        writer.u32(offsets[path])

    for path in pool:
        writer.cstring(path, PATH_ENCODING)

    writer.align(ALIGNMENT)
    return writer.getvalue()


def _reader(data: Buffer) -> BinaryReader:
    if not is_bsft(data):
        raise FormatError(
            "not a table of stream files: it doesn't start with bsft", code="bad-magic", where="the file header"
        )

    return BinaryReader(data, ByteOrder.BIG)


def _offsets(reader: BinaryReader) -> list[int]:
    _, count = reader.unpack_at(0, HEADER_FORMAT)
    return [offset for (offset,) in reader.unpack_records_at(HEADER_SIZE, "I", count)]


def _path(reader: BinaryReader, offset: int) -> str:
    return reader.cstring_at(offset, PATH_ENCODING)
