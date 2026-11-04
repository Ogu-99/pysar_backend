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
    # A bank and a program
    INSTRUMENT = 6
    # A bank, a program and a zone, counted through the instrument's tables
    ZONE = 7
    # The file whose wave archive has the wave, and its index
    WAVE = 8
    # A wave sound data file and the index of an entry
    WAVE_SOUND_ENTRY = 9
    # A group and a file it stores
    GROUP_ITEM = 10
    # A wave archive of the archive's own, like JAudio2's .aw files
    WAVE_ARCHIVE = 11

    @property
    def size(self) -> int:
        return _SIZES.get(self, 1)


_SIZES = {
    Kind.INSTRUMENT: 2,
    Kind.ZONE: 3,
    Kind.WAVE: 2,
    Kind.WAVE_SOUND_ENTRY: 2,
    Kind.GROUP_ITEM: 2,
}

# The kinds this version knows, by their number
_KINDS = {kind.value: kind for kind in Kind}


class Status(enum.Enum):
    """Whether an archive had a trailer"""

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
    if sum(len(entries) for entries in marks.values()) > MAX_MARKS:
        raise ValueError(f"A Pysar trailer cannot contain more than {MAX_MARKS} marks.")

    payload = bytearray()
    for kind in sorted(marks):
        if not marks[kind]:
            continue

        payload += bytes([kind, kind.size])
        _write_number(payload, len(marks[kind]))
        for mark in sorted(marks[kind]):
            if len(mark) != kind.size or min(mark) < 0:
                raise ValueError(f"{mark} isn't a mark of a {kind.name.lower()}")

            for number in mark:
                _write_number(payload, number)

    if not payload:
        return b""

    if len(payload) > MAX_SIZE:
        raise ValueError(f"Pysar trailer data cannot exceed {MAX_SIZE} bytes.")

    header = HEADER.pack(MAGIC, VERSION, len(payload))
    return header + payload + CHECKSUM.pack(zlib.crc32(payload))


def _current(data: bytes) -> tuple[bytes, int]:
    _, version, size = HEADER.unpack_from(data)
    if version != VERSION or not 0 < size <= MAX_SIZE:
        raise ValueError("The trailer's header is broken")

    if len(data) != HEADER.size + size + CHECKSUM.size:
        raise ValueError("The trailer doesn't end where the file ends")

    (checksum,) = CHECKSUM.unpack_from(data, HEADER.size + size)
    return data[HEADER.size : HEADER.size + size], checksum


def _old(data: bytes) -> tuple[bytes, int]:
    footer = OLD_FOOTER.unpack_from(data, len(data) - OLD_FOOTER.size)
    _, version, flags, reserved, size, checksum = footer
    if version != VERSION or flags or reserved or not 0 < size <= MAX_SIZE:
        raise ValueError("The old trailer's footer is broken")

    if len(data) != size + OLD_FOOTER.size:
        raise ValueError("The old trailer doesn't start where the archive ends")

    return data[:size], checksum


def _read_marks(payload: bytes, checksum: int) -> Trailer:
    if zlib.crc32(payload) != checksum:
        raise ValueError("The trailer's checksum doesn't match")

    trailer = Trailer()
    position = 0
    count_so_far = 0
    while position < len(payload):
        if position + 2 > len(payload):
            raise ValueError("The trailer ends in a list of marks")

        code, size = payload[position], payload[position + 1]
        position += 2
        if not 0 < size <= MAX_NUMBERS:
            raise ValueError("A list of marks has a broken size")

        count, position = _read_number(payload, position)
        count_so_far += count

        # Every number takes a byte at least
        if count_so_far > MAX_MARKS or count > (len(payload) - position) // size:
            raise ValueError("A list of marks is too long")

        kind = _KINDS.get(code)
        if kind is not None and kind.size != size:
            raise ValueError(f"Marks of a {kind.name.lower()} have {size} numbers")

        for _ in range(count):
            numbers = []
            for _ in range(size):
                number, position = _read_number(payload, position)
                numbers.append(number)

            # Marks of kinds that newer versions might add are left out
            if kind is not None:
                trailer.marks.setdefault(kind, set()).add(tuple(numbers))

    return trailer


def _read_number(data: bytes, position: int) -> tuple[int, int]:
    number = 0
    for index in range(MAX_NUMBER_BYTES):
        if position >= len(data):
            raise ValueError("The trailer ends in a number")

        byte = data[position]
        position += 1
        number |= (byte & LOW_BITS) << (VALUE_BITS * index)
        if not byte & MORE:
            return number, position

    raise ValueError("A number of the trailer is too long")


def _write_number(data: bytearray, number: int) -> None:
    if not 0 <= number < 1 << (VALUE_BITS * MAX_NUMBER_BYTES):
        raise ValueError(f"Trailer number {number} exceeds the supported range.")

    while number > LOW_BITS:
        data.append(number & LOW_BITS | MORE)
        number >>= VALUE_BITS

    data.append(number)
