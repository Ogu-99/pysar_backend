"""Store PySAR metadata after an archive's native data.

read() detects the optional trailer and returns its marks. write() encodes supported mark kinds.
Marks preserve editor information that the archive's own format cannot represent.
"""

import enum
import struct
import zlib
from dataclasses import dataclass, field

from pysar_core.binary import Buffer

MAGIC = b"PYSAR\0\0\0"
VERSION = 1
HEADER = struct.Struct(">8sBI")
CHECKSUM = struct.Struct(">I")

OLD_MAGIC = b"PSMD"
OLD_FOOTER = struct.Struct(">4sBBHII")

MAX_SIZE = 1024 * 1024
MAX_MARKS = 100_000
MAX_NUMBERS = 8

VALUE_BITS = 7
MORE = 0x80
LOW_BITS = MORE - 1
MAX_NUMBER_BYTES = 10


class Kind(enum.IntEnum):
    SOUND = 1
    BANK = 2
    PLAYER = 3
    GROUP = 4
    FILE = 5
    # Coordinates: bank index and program number.
    INSTRUMENT = 6
    # Coordinates: bank index then program number then flattened zone index.
    ZONE = 7
    # Coordinates: owning file index and wave index.
    WAVE = 8
    # Coordinates: wave-sound file index and entry index.
    WAVE_SOUND_ENTRY = 9
    # Coordinates: group index and stored file index.
    GROUP_ITEM = 10
    # Archive-owned wave storage such as a JAudio2 AW file.
    WAVE_ARCHIVE = 11

    @property
    def size(self) -> int:
        return _SIZES.get(self, 1)


_SIZES = {Kind.INSTRUMENT: 2, Kind.ZONE: 3, Kind.WAVE: 2, Kind.WAVE_SOUND_ENTRY: 2, Kind.GROUP_ITEM: 2}

_KINDS = {kind.value: kind for kind in Kind}


class Status(enum.Enum):
    """Describe whether trailer bytes are absent, valid or malformed."""

    NONE = "none"
    VALID = "valid"
    BROKEN = "broken"


@dataclass(slots=True)
class Trailer:
    marks: dict[Kind, set[tuple[int, ...]]] = field(default_factory=dict)
    status: Status = Status.VALID


def read(data: Buffer) -> Trailer:
    data = bytes(data)
    if not data:
        return Trailer(status=Status.NONE)

    try:
        if data.startswith(MAGIC):
            return _read_marks(*_current(data))

        if data[-OLD_FOOTER.size : -OLD_FOOTER.size + len(OLD_MAGIC)] == OLD_MAGIC:
            return _read_marks(*_old(data))
    except (ValueError, struct.error):
        return Trailer(status=Status.BROKEN)

    return Trailer(status=Status.NONE)


def write(marks: dict[Kind, set[tuple[int, ...]]]) -> bytes:
    mark_count = sum(len(entries) for entries in marks.values())
    if mark_count > MAX_MARKS:
        raise ValueError(f"pysar trailer has {mark_count} marks, maximum is {MAX_MARKS}")

    payload = bytearray()
    for kind in sorted(marks):
        if not marks[kind]:
            continue

        payload += bytes([kind, kind.size])
        _write_number(payload, len(marks[kind]))
        for mark in sorted(marks[kind]):
            if len(mark) != kind.size or min(mark) < 0:
                raise ValueError(f"mark {mark!r} has the wrong shape for {kind.name.lower()}")

            for number in mark:
                _write_number(payload, number)

    if not payload:
        return b""

    if len(payload) > MAX_SIZE:
        raise ValueError(f"pysar trailer payload has {len(payload)} bytes, maximum is {MAX_SIZE}")

    header = HEADER.pack(MAGIC, VERSION, len(payload))
    return header + payload + CHECKSUM.pack(zlib.crc32(payload))


def _current(data: bytes) -> tuple[bytes, int]:
    _, version, size = HEADER.unpack_from(data)
    if version != VERSION:
        raise ValueError(f"pysar trailer version is {version}, expected {VERSION}")
    if not 0 < size <= MAX_SIZE:
        raise ValueError(f"pysar trailer payload size must be 1..{MAX_SIZE}, got {size}")

    if len(data) != HEADER.size + size + CHECKSUM.size:
        raise ValueError(f"pysar trailer has {len(data)} bytes, expected {HEADER.size + size + CHECKSUM.size}")

    (checksum,) = CHECKSUM.unpack_from(data, HEADER.size + size)
    return data[HEADER.size : HEADER.size + size], checksum


def _old(data: bytes) -> tuple[bytes, int]:
    footer = OLD_FOOTER.unpack_from(data, len(data) - OLD_FOOTER.size)
    _, version, flags, reserved, size, checksum = footer
    if version != VERSION:
        raise ValueError(f"psmd trailer version is {version}, expected {VERSION}")
    if flags or reserved:
        raise ValueError(f"psmd trailer flags {flags} and reserved field {reserved} must both be zero")
    if not 0 < size <= MAX_SIZE:
        raise ValueError(f"psmd trailer payload size must be 1..{MAX_SIZE}, got {size}")

    if len(data) != size + OLD_FOOTER.size:
        raise ValueError(f"psmd trailer has {len(data)} bytes, expected {size + OLD_FOOTER.size}")

    return data[:size], checksum


def _read_marks(payload: bytes, checksum: int) -> Trailer:
    if zlib.crc32(payload) != checksum:
        raise ValueError(f"pysar trailer checksum is 0x{checksum:08X}, computed 0x{zlib.crc32(payload):08X}")

    trailer = Trailer()
    position = 0
    count_so_far = 0
    while position < len(payload):
        if position + 2 > len(payload):
            raise ValueError(f"pysar trailer mark header at {position} needs 2 bytes, got {len(payload) - position}")

        code, size = payload[position], payload[position + 1]
        position += 2
        if not 0 < size <= MAX_NUMBERS:
            raise ValueError(f"pysar trailer mark width must be 1..{MAX_NUMBERS}, got {size}")

        count, position = _read_number(payload, position)
        count_so_far += count

        # Each encoded integer consumes at least one byte.
        if count_so_far > MAX_MARKS:
            raise ValueError(f"pysar trailer has {count_so_far} marks, maximum is {MAX_MARKS}")
        if count > (len(payload) - position) // size:
            raise ValueError(f"pysar trailer group declares {count} marks in {len(payload) - position} remaining bytes")

        kind = _KINDS.get(code)
        if kind is not None and kind.size != size:
            raise ValueError(f"pysar {kind.name.lower()} marks have {size} numbers, expected {kind.size}")

        for _ in range(count):
            numbers = []
            for _ in range(size):
                number, position = _read_number(payload, position)
                numbers.append(number)

            # Unknown mark kinds belong to newer trailer versions and are intentionally ignored.
            if kind is not None:
                trailer.marks.setdefault(kind, set()).add(tuple(numbers))

    return trailer


def _read_number(data: bytes, position: int) -> tuple[int, int]:
    number = 0
    for index in range(MAX_NUMBER_BYTES):
        if position >= len(data):
            raise ValueError(f"pysar trailer number at {position} has no terminating byte")

        byte = data[position]
        position += 1
        number |= (byte & LOW_BITS) << (VALUE_BITS * index)
        if not byte & MORE:
            return number, position

    raise ValueError(f"pysar trailer number ending at {position} exceeds {MAX_NUMBER_BYTES} bytes")


def _write_number(data: bytearray, number: int) -> None:
    if not 0 <= number < 1 << (VALUE_BITS * MAX_NUMBER_BYTES):
        raise ValueError(f"trailer number {number} exceeds the supported range")

    while number > LOW_BITS:
        data.append(number & LOW_BITS | MORE)
        number >>= VALUE_BITS

    data.append(number)
