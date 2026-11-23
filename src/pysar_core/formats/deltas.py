"""Store a file as its difference from another version of the same file.

encode() keeps only the parts of a file its base doesn't already have, also where edits moved them. decode() rebuilds
the file from that base. Saving an edited archive moves most of its data. Comparing position by position would miss
that, so the native encoder looks for the base's blocks at every offset.

A delta is a zstd frame holding a header and then instructions until the end:

- header: MAGIC, VERSION, the base's size and CRC-32, the file's size and CRC-32. Sizes are varints and CRCs are
  4-byte little-endian.
- add: varint `length << 1`, then that many new bytes.
- copy: varint `length << 1 | 1`, then the zigzag varint offset of the copied bytes in the base. It counts from the
  end of the previous copy.

    >>> base = bytes(range(256)) * 64
    >>> decode(base, encode(base, base[:4000] + b"new" + base[4000:])) == base[:4000] + b"new" + base[4000:]
    True
"""

import zlib

import zstandard

from pysar_core.binary import Buffer
from pysar_core.errors import FormatError
from pysar_core.formats import _delta

MAGIC = b"PDLT"
VERSION = 1
# Fast enough to run on every save. The instructions are mostly small numbers and new audio.
LEVEL = 3


def encode(base: Buffer, data: Buffer) -> bytes:
    header = bytearray(MAGIC)
    header.append(VERSION)
    for part in (base, data):
        _put_varint(header, len(part))
        header += zlib.crc32(part).to_bytes(4, "little")
    return zstandard.ZstdCompressor(level=LEVEL).compress(bytes(header) + _delta.encode(base, data))


def decode(base: Buffer, delta: Buffer) -> bytes:
    """Rebuild the file a delta was made of.

    Raises:
        FormatError: If delta isn't one, was made from another base or is damaged.
    """
    stream, at = _opened(delta)
    base_size, at = _varint(stream, at)
    base_crc, at = int.from_bytes(stream[at : at + 4], "little"), at + 4
    size, at = _varint(stream, at)
    crc, at = int.from_bytes(stream[at : at + 4], "little"), at + 4
    if base_size != len(base) or base_crc != zlib.crc32(base):
        raise FormatError(f"delta was made from another base of {base_size} bytes, got {len(base)} bytes")

    source = memoryview(base)
    rebuilt = bytearray()
    expected = 0
    while at < len(stream):
        tag, at = _varint(stream, at)
        length = tag >> 1
        if tag & 1:
            shift, at = _varint(stream, at)
            start = expected + ((shift >> 1) ^ -(shift & 1))
            if start < 0 or start + length > len(source):
                raise FormatError(
                    f"delta copies {length} bytes at {start}, outside the {len(source)}-byte base", code="bad-offset"
                )
            rebuilt += source[start : start + length]
            expected = start + length
        else:
            if at + length > len(stream):
                raise FormatError(f"delta ends inside {length} added bytes", code="truncated")
            rebuilt += stream[at : at + length]
            at += length

    if len(rebuilt) != size or zlib.crc32(rebuilt) != crc:
        raise FormatError(f"delta rebuilt {len(rebuilt)} bytes that don't match the recorded {size}")
    return bytes(rebuilt)


def copied(delta: Buffer) -> int:
    """Count the bytes a delta copies from its base. Few means the file was replaced rather than edited.

    Raises:
        FormatError: If delta isn't one or is damaged.
    """
    stream, at = _opened(delta)
    for _ in range(2):
        _, at = _varint(stream, at)
        at += 4

    total = 0
    while at < len(stream):
        tag, at = _varint(stream, at)
        if tag & 1:
            _, at = _varint(stream, at)
            total += tag >> 1
        else:
            at += tag >> 1

    return total


def _opened(delta: Buffer) -> tuple[memoryview, int]:
    """Decompress a delta and check its magic and version. Returns the stream and the offset after them."""
    try:
        stream = memoryview(zstandard.ZstdDecompressor().decompress(bytes(delta)))
    except zstandard.ZstdError as error:
        raise FormatError(f"cannot decompress delta of {len(delta)} bytes") from error
    if bytes(stream[: len(MAGIC)]) != MAGIC:
        raise FormatError(f"expected delta magic {MAGIC!r}, got {bytes(stream[: len(MAGIC)])!r}", code="bad-magic")
    if stream[len(MAGIC)] != VERSION:
        raise FormatError(f"unsupported delta version {stream[len(MAGIC)]}, expected {VERSION}", code="unknown-version")

    return stream, len(MAGIC) + 1


def _put_varint(out: bytearray, value: int) -> None:
    while value >= 0x80:
        out.append(value & 0x7F | 0x80)
        value >>= 7
    out.append(value)


def _varint(stream: memoryview, at: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        if at >= len(stream):
            raise FormatError("delta ends inside a number", code="truncated")
        byte = stream[at]
        at += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, at
        shift += 7
