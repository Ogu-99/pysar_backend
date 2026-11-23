"""Read and update the AMTA records that describe each BARS asset.

Only version 5 records are understood. They start with section offsets, then the asset's name hash, flags and channel
layout. A data section holds loudness statistics and an amplitude envelope. Optional marker records name sample
positions, like interactive music transitions. The name string comes last.

read() parses the fields Pysar knows. renamed(), with_recording() and with_markers() return updated copies and keep
every other byte.

The data section starts with a field mask. Retail masks always set the low four bits, so four floats follow at fixed
offsets: the sample peak as a fraction of full scale, an unidentified level, the highest momentary loudness and the
integrated loudness. Both loudness values are ITU-R BS.1770 LUFS over 400 ms blocks every 100 ms, with blocks past the
end padded with silence, or with the loop again for looping recordings. They were checked against retail records.
"""

import struct
import zlib
from collections.abc import Sequence
from dataclasses import dataclass

from pysar_core.binary import Buffer
from pysar_core.errors import FormatError, UnsupportedError

MAGIC = b"AMTA"
VERSION_5 = 0x0500
NAME_ENCODING = "utf-8"

SIZE_OFFSET = 0x08
DATA_OFFSET = 0x10
MARKER_OFFSET = 0x14
NAME_REFERENCE = 0x24
NAME_HASH = 0x28
FLAGS = 0x2C
LAYOUT = 0x30
# Offsets in the data section. Each value is stored when its bit in the field mask is set.
PEAK = 4
MOMENTARY = 12
INTEGRATED = 16
PEAK_BIT = 0x1
MOMENTARY_BIT = 0x4
INTEGRATED_BIT = 0x8
ALIGNMENT = 4

FLAG_STREAMED = 0x1
FLAG_LOOP = 0x4
_MARKER = struct.Struct("<4I")


@dataclass(frozen=True, slots=True)
class Marker:
    """A named sample position. Length 0 marks a point."""

    id: int
    name: str
    start: int
    length: int


@dataclass(frozen=True, slots=True)
class Amta:
    """A record's known fields.

    Attributes:
        layout: Bytes between the flags and the data section. Their meaning depends on the channel and track counts.
        peak: Highest absolute sample as a fraction of full scale. None if the record doesn't store it.
        momentary: Highest momentary loudness in LUFS. None if the record doesn't store it.
        integrated: Integrated loudness in LUFS. None if the record doesn't store it.
    """

    name: str
    name_hash: int
    flags: int
    layout: bytes
    peak: float | None
    markers: tuple[Marker, ...]
    momentary: float | None = None
    integrated: float | None = None

    @property
    def streamed(self) -> bool:
        return bool(self.flags & FLAG_STREAMED)

    @property
    def loops(self) -> bool:
        return bool(self.flags & FLAG_LOOP)


def is_version_5(data: Buffer) -> bool:
    return len(data) >= LAYOUT and bytes(data[:4]) == MAGIC and _u16(data, 6) == VERSION_5


def read(data: Buffer) -> Amta:
    _check(data)
    name_at = _name_at(data)
    data_at = _u32(data, DATA_OFFSET)
    layout_end = data_at if data_at else min(name_at, len(data))
    peak, momentary, integrated = (_stored(data, data_at, name_at, bit, at) for bit, at in _STATISTICS)

    return Amta(
        _cstring(data, name_at),
        _u32(data, NAME_HASH),
        _u32(data, FLAGS),
        bytes(data[LAYOUT:layout_end]) if layout_end > LAYOUT else b"",
        peak,
        _markers(data),
        momentary,
        integrated,
    )


_STATISTICS = ((PEAK_BIT, PEAK), (MOMENTARY_BIT, MOMENTARY), (INTEGRATED_BIT, INTEGRATED))


def _stored(data: Buffer, data_at: int, end: int, bit: int, at: int) -> float | None:
    """Read a float of the data section, None unless the field mask stores it and every field before it."""
    lower = (bit << 1) - 1
    if not data_at or data_at + at + 4 > end or (_u32(data, data_at) & lower) != lower:
        return None
    value: float = struct.unpack_from("<f", data, data_at + at)[0]
    return value


def renamed(data: Buffer, name: str) -> bytes:
    """Return a copy with a new name and name hash.

    Raises:
        UnsupportedError: If other data follows the name. Moving it would break offsets Pysar doesn't know.
    """
    _check(data)
    name_at = _name_at(data)
    old_end = name_at + len(_cstring(data, name_at).encode(NAME_ENCODING)) + 1
    if any(data[old_end:]):
        raise UnsupportedError("amta record has data after its name, so its name can't change")

    encoded = name.encode(NAME_ENCODING)
    if b"\0" in encoded:
        raise ValueError(f"asset name contains a NUL character: {name!r}")

    end = name_at + len(encoded) + 1
    size = (end + ALIGNMENT - 1) // ALIGNMENT * ALIGNMENT
    renamed = bytearray(data[:name_at]) + encoded + bytes(size - name_at - len(encoded))
    struct.pack_into("<I", renamed, SIZE_OFFSET, size)
    struct.pack_into("<I", renamed, NAME_HASH, zlib.crc32(encoded))
    return bytes(renamed)


def with_recording(
    data: Buffer, *, loops: bool, peak: float | None, momentary: float | None = None, integrated: float | None = None
) -> bytes:
    """Return a copy describing a new recording's loop flag, sample peak and loudness.

    Values the record has no field for are left out.

    Args:
        peak: Highest absolute sample as a fraction of full scale. None keeps the stored peak.
        momentary: Highest momentary loudness in LUFS. None keeps the stored value.
        integrated: Integrated loudness in LUFS. None keeps the stored value.
    """
    _check(data)
    updated = bytearray(data)
    flags = _u32(data, FLAGS)
    flags = flags | FLAG_LOOP if loops else flags & ~FLAG_LOOP
    struct.pack_into("<I", updated, FLAGS, flags)
    data_at = _u32(data, DATA_OFFSET)
    if not data_at or data_at + INTEGRATED + 4 > _name_at(data):
        return bytes(updated)

    mask = _u32(data, data_at)
    for value, bit, at in (
        (peak, PEAK_BIT, PEAK),
        (momentary, MOMENTARY_BIT, MOMENTARY),
        (integrated, INTEGRATED_BIT, INTEGRATED),
    ):
        # The fixed offsets hold only while every lower field is stored too.
        lower = (bit << 1) - 1
        if value is not None and (mask & lower) == lower:
            struct.pack_into("<f", updated, data_at + at, value)
    return bytes(updated)


def with_markers(data: Buffer, markers: Sequence[Marker]) -> bytes:
    """Return a copy with markers at new sample positions.

    Raises:
        ValueError: If markers don't list the stored markers' IDs and names in their stored order.
    """
    _check(data)
    stored = _markers(data)
    if [(marker.id, marker.name) for marker in markers] != [(marker.id, marker.name) for marker in stored]:
        raise ValueError(f"markers must be the record's {len(stored)} markers in order, got {markers!r}")
    updated = bytearray(data)
    at = _u32(data, MARKER_OFFSET)
    for index, marker in enumerate(markers):
        if marker.start < 0 or marker.length < 0:
            raise ValueError(f"marker {marker.name!r} must start and last 0 or more samples, got {marker!r}")
        struct.pack_into("<II", updated, at + 4 + index * _MARKER.size + 8, marker.start, marker.length)
    return bytes(updated)


def _check(data: Buffer) -> None:
    if bytes(data[:4]) != MAGIC:
        raise FormatError("amta record is missing its AMTA signature", code="bad-magic", where="the file header")
    if bytes(data[4:6]) != b"\xff\xfe":
        raise UnsupportedError("big-endian AMTA records aren't supported", where="the file header")
    if _u16(data, 6) != VERSION_5:
        raise UnsupportedError(
            f"amta version 0x{_u16(data, 6):04X} isn't supported, expected 0x0500",
            code="unknown-version",
            where="the file header",
        )
    if len(data) < LAYOUT or _u32(data, SIZE_OFFSET) != len(data):
        raise FormatError(
            f"amta record declares {_u32(data, SIZE_OFFSET)} bytes but has {len(data)}",
            code="truncated" if _u32(data, SIZE_OFFSET) > len(data) else "bad-layout",
            where="the file header",
        )


def _name_at(data: Buffer) -> int:
    at = NAME_REFERENCE + _u32(data, NAME_REFERENCE)
    if not NAME_REFERENCE + 4 <= at < len(data):
        raise FormatError(f"amta name offset 0x{at:X} is outside its {len(data)}-byte record", code="bad-offset")
    return at


def _markers(data: Buffer) -> tuple[Marker, ...]:
    at = _u32(data, MARKER_OFFSET)
    if not at:
        return ()
    if at + 4 > len(data):
        raise FormatError(
            f"amta marker table at 0x{at:X} is outside its {len(data)}-byte record",
            code="bad-offset",
            where="the marker table",
        )

    count = _u32(data, at)
    if at + 4 + count * _MARKER.size > len(data):
        raise FormatError(
            f"amta marker table at 0x{at:X} has {count} markers but the record ends first",
            code="bad-count",
            where="the marker table",
        )

    markers = []
    for index in range(count):
        record = at + 4 + index * _MARKER.size
        marker_id, name, start, length = _MARKER.unpack_from(data, record)
        # Name offsets count from the field itself.
        markers.append(Marker(marker_id, _cstring(data, record + 4 + name), start, length))
    return tuple(markers)


def _cstring(data: Buffer, at: int) -> str:
    view = bytes(data[at:])
    end = view.find(b"\0")
    if end < 0:
        raise FormatError(f"amta string at 0x{at:X} has no terminator", code="bad-string")
    return view[:end].decode(NAME_ENCODING)


def _u16(data: Buffer, at: int) -> int:
    value: int = struct.unpack_from("<H", data, at)[0]
    return value


def _u32(data: Buffer, at: int) -> int:
    value: int = struct.unpack_from("<I", data, at)[0]
    return value
