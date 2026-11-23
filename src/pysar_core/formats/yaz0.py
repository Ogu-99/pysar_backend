"""Compress and decompress Nintendo Yaz0 data.

decompress() validates the wrapper and translates native decoder errors. compress() accepts compression levels 1
through 9. The native implementation performs the byte-stream coding.
"""

from pysar_core.binary import Buffer
from pysar_core.errors import FormatError, WriteError
from pysar_core.formats import _yaz0

MAGIC = b"Yaz0"
HEADER_SIZE = 0x10

SIZE_OFFSET = 4
SIZE_BYTES = 4

MIN_LEVEL = 1
MAX_LEVEL = 9
DEFAULT_LEVEL = 7


def is_yaz0(data: Buffer) -> bool:
    return len(data) >= HEADER_SIZE and bytes(data[: len(MAGIC)]) == MAGIC


def decompressed_size(data: Buffer) -> int:
    if not is_yaz0(data):
        raise FormatError("the data isn't compressed with Yaz0", code="bad-magic")

    size = bytes(data[SIZE_OFFSET : SIZE_OFFSET + SIZE_BYTES])
    return int.from_bytes(size, "big")


def decompress(data: Buffer) -> bytes:
    try:
        return _yaz0.decompress(data)
    except ValueError as error:
        raise FormatError(f"cannot decompress Yaz0 data of {len(data)} bytes") from error


def decompress_start(data: Buffer, size: int) -> bytes:
    wanted = min(size, decompressed_size(data))

    view = bytes(data[: HEADER_SIZE + wanted + wanted // 8 + 4])
    out = bytearray()
    position = HEADER_SIZE
    while len(out) < wanted and position < len(view):
        flags = view[position]
        position += 1
        for bit in reversed(range(8)):
            if len(out) >= wanted or position >= len(view):
                break

            if flags >> bit & 1:
                out.append(view[position])
                position += 1
            else:
                position = _repeat(view, position, out)

    return bytes(out[:wanted])


def _repeat(view: bytes, position: int, out: bytearray) -> int:
    step = view[position : position + 3]
    if len(step) < 2 or (step[0] >> 4 == 0 and len(step) < 3):
        return len(view)

    distance = ((step[0] & 0x0F) << 8 | step[1]) + 1
    count = step[0] >> 4
    count, size = (step[2] + 0x12, 3) if count == 0 else (count + 2, 2)
    if distance > len(out):
        raise FormatError("yaz0 data repeats bytes from before its start", code="bad-offset")

    for _ in range(count):
        out.append(out[-distance])

    return position + size


def compress(data: Buffer, *, level: int = DEFAULT_LEVEL) -> bytes:
    try:
        return _yaz0.compress(data, level)
    except OverflowError as error:
        raise WriteError(f"cannot compress {len(data)} bytes as Yaz0") from error
