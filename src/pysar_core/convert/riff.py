from collections.abc import Iterable, Iterator
from contextlib import contextmanager

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer
from pysar_core.errors import FormatError
from pysar_core.platform import ByteOrder

# A chunk starts with its id and then its size, 4 bytes each
CHUNK_ID_SIZE = 4
CHUNK_HEADER_SIZE = 8
FORM_TYPE_SIZE = 4
RIFF_HEADER_SIZE = CHUNK_HEADER_SIZE + FORM_TYPE_SIZE
CHUNK_ALIGNMENT = 2

Chunk = tuple[bytes, memoryview]


#
# Reading
#


def form_type(data: Buffer) -> bytes | None:
    if len(data) < RIFF_HEADER_SIZE or bytes(data[:CHUNK_ID_SIZE]) != b"RIFF":
        return None

    return bytes(data[CHUNK_HEADER_SIZE:RIFF_HEADER_SIZE])


def riff_chunks(data: Buffer) -> Iterator[Chunk]:
    reader = BinaryReader(data, ByteOrder.LITTLE)
    end = min(len(data), CHUNK_HEADER_SIZE + reader.u32_at(CHUNK_ID_SIZE))
    return _chunks(reader, RIFF_HEADER_SIZE, end)


def list_chunks(contents: Buffer) -> tuple[bytes, dict[bytes, memoryview]]:
    form, items = list_items(contents)
    return form, by_id(items)


def list_items(contents: Buffer) -> tuple[bytes, list[Chunk]]:
    if len(contents) < FORM_TYPE_SIZE:
        raise FormatError("A LIST chunk has no form type")

    reader = BinaryReader(contents, ByteOrder.LITTLE)
    form = bytes(contents[:FORM_TYPE_SIZE])
    return form, list(_chunks(reader, FORM_TYPE_SIZE, len(contents)))


def by_id(chunks: Iterable[Chunk]) -> dict[bytes, memoryview]:
    found: dict[bytes, memoryview] = {}
    for chunk_id, contents in chunks:
        found.setdefault(chunk_id, contents)

    return found


def text(stored: Buffer) -> str:
    return bytes(stored).split(b"\0")[0].decode("latin-1")


def _chunks(reader: BinaryReader, offset: int, end: int) -> Iterator[Chunk]:
    while offset + CHUNK_HEADER_SIZE <= end:
        chunk_id, size = reader.unpack_at(offset, "4sI")
        start = offset + CHUNK_HEADER_SIZE
        if start + size > end:
            raise FormatError(f"Chunk {chunk_id!r} runs past its end", offset=offset)

        yield chunk_id, reader.view_at(start, size)

        offset = start + size + size % CHUNK_ALIGNMENT


#
# Writing
#


@contextmanager
def write_list(writer: BinaryWriter, chunk_id: bytes, form: bytes) -> Iterator[None]:
    writer.write(chunk_id)
    size = writer.reserve("I")
    start = writer.pos
    writer.write(form)
    yield
    writer.fill(size, writer.pos - start)


def write_chunk(writer: BinaryWriter, chunk_id: bytes, contents: Buffer) -> None:
    writer.write(chunk_id)
    writer.u32(len(contents))
    writer.write(contents)
    writer.align(CHUNK_ALIGNMENT)


def zstr(value: str) -> bytes:
    data = value.encode("ascii", "replace") + b"\0"
    return data + b"\0" * (len(data) % CHUNK_ALIGNMENT)
