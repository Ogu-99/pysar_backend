"""Read and write RIFF chunks.

WAV and instrument-bank formats share these chunk readers and writers. Read views borrow contiguous input buffers.
Noncontiguous inputs are copied. Lengths and offsets count bytes regardless of the input buffer's element format.
Chunk payloads exclude their headers and alignment bytes. Duplicate IDs keep their first occurrence in by_id().
"""

from collections.abc import Iterable, Iterator
from contextlib import contextmanager

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer
from pysar_core.errors import FormatError
from pysar_core.platform import ByteOrder

CHUNK_ID_SIZE = 4
CHUNK_HEADER_SIZE = 8
FORM_TYPE_SIZE = 4
RIFF_HEADER_SIZE = CHUNK_HEADER_SIZE + FORM_TYPE_SIZE
CHUNK_ALIGNMENT = 2

Chunk = tuple[bytes, memoryview]


def form_type(data: Buffer) -> bytes | None:
    data = _byte_view(data)
    if len(data) < RIFF_HEADER_SIZE or bytes(data[:CHUNK_ID_SIZE]) != b"RIFF":
        return None

    return bytes(data[CHUNK_HEADER_SIZE:RIFF_HEADER_SIZE])


def riff_chunks(data: Buffer) -> Iterator[Chunk]:
    data = _byte_view(data)
    if len(data) < RIFF_HEADER_SIZE or bytes(data[:CHUNK_ID_SIZE]) != b"RIFF":
        raise FormatError(f"expected a RIFF header, got {bytes(data[:RIFF_HEADER_SIZE])!r}", offset=0)

    reader = BinaryReader(data, ByteOrder.LITTLE)
    end = CHUNK_HEADER_SIZE + reader.u32_at(CHUNK_ID_SIZE)
    if not RIFF_HEADER_SIZE <= end <= len(data):
        raise FormatError(f"riff size ends at {end}, expected {RIFF_HEADER_SIZE}..{len(data)}", offset=CHUNK_ID_SIZE)

    return _chunks(reader, RIFF_HEADER_SIZE, end)


def list_chunks(contents: Buffer) -> tuple[bytes, dict[bytes, memoryview]]:
    form, items = list_items(contents)
    return form, by_id(items)


def list_items(contents: Buffer) -> tuple[bytes, list[Chunk]]:
    contents = _byte_view(contents)
    if len(contents) < FORM_TYPE_SIZE:
        raise FormatError(f"list payload has {len(contents)} bytes, expected at least {FORM_TYPE_SIZE}")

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


def _byte_view(data: Buffer) -> memoryview:
    view = memoryview(data)
    return view.cast("B") if view.c_contiguous else memoryview(view.tobytes())


def _chunks(reader: BinaryReader, offset: int, end: int) -> Iterator[Chunk]:
    while offset + CHUNK_HEADER_SIZE <= end:
        chunk_id, size = reader.unpack_at(offset, "4sI")
        start = offset + CHUNK_HEADER_SIZE
        if start + size > end:
            raise FormatError(f"chunk {chunk_id!r} ends at {start + size}, past container end {end}", offset=offset)

        yield chunk_id, reader.view_at(start, size)

        offset = start + size + size % CHUNK_ALIGNMENT

    if offset < end:
        raise FormatError(f"chunk header has {end - offset} bytes, expected {CHUNK_HEADER_SIZE}", offset=offset)


@contextmanager
def write_list(writer: BinaryWriter, chunk_id: bytes, form: bytes) -> Iterator[None]:
    writer.write(chunk_id)
    size = writer.reserve("I")
    start = writer.pos
    writer.write(form)
    yield
    writer.fill(size, writer.pos - start)


def write_chunk(writer: BinaryWriter, chunk_id: bytes, contents: Buffer) -> None:
    contents = _byte_view(contents)
    writer.write(chunk_id)
    writer.u32(len(contents))
    writer.write(contents)
    writer.align(CHUNK_ALIGNMENT)


def zstr(value: str) -> bytes:
    data = value.encode("ascii", "replace") + b"\0"
    return data + b"\0" * (len(data) % CHUNK_ALIGNMENT)
