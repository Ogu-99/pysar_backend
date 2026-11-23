"""Read and write JAudio melody tables.

read_table() loads BMT names and parameters. read_code() loads BME entry offsets with shared code.
The corresponding writers preserve those layouts for game music control.
"""

from dataclasses import dataclass, field

from pysar_core.binary import BinaryReader, Buffer, align_up
from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.platform import ByteOrder

TABLE_HEADER_FORMAT = "IIII"
TABLE_HEADER_SIZE = 0x10
PARAMS_FORMAT = "BBBBHBB"
PARAMS_SIZE = 8
ALIGNMENT = 0x40
COUNT_SIZE = 4
OFFSET_SIZE = 4


@dataclass(frozen=True, slots=True)
class MelodyParams:
    priority: int
    chord_volume: int
    unknown_0x02: int
    unknown_0x03: int
    unknown_0x04: int
    unknown_0x06: int
    unknown_0x07: int


@dataclass(slots=True)
class MelodyTable:
    params: list[MelodyParams] = field(default_factory=list)
    names: list[str] = field(default_factory=list)


@dataclass(slots=True)
class MelodyCode:
    starts: list[int] = field(default_factory=list)
    code: bytes = b""

    def code_of(self, index: int) -> bytes:
        start = self.starts[index]
        later = [each for each in self.starts if each > start]
        end = min(later, default=self.code_start + len(self.code))
        return self.code[start - self.code_start : end - self.code_start]

    @property
    def code_start(self) -> int:
        return COUNT_SIZE + OFFSET_SIZE * len(self.starts)


def read_table(data: Buffer) -> MelodyTable:
    reader = BinaryReader(data, ByteOrder.BIG)
    if reader.size < TABLE_HEADER_SIZE:
        raise FormatError("the BMT is shorter than its header", code="truncated", where="the file header")

    count, params_at, names_at, _ = reader.unpack_at(0, TABLE_HEADER_FORMAT)
    table = MelodyTable()
    for index in range(count):
        values = reader.unpack_at(params_at + index * PARAMS_SIZE, PARAMS_FORMAT)
        table.params.append(MelodyParams(*values))

    for offset in reader.unpack_at(names_at, f"{count}I"):
        table.names.append(reader.cstring_at(offset))

    if write_table(table) != bytes(data):
        raise UnsupportedError("bmts laid out otherwise than Super Mario Galaxy's aren't supported")

    return table


def read_code(data: Buffer) -> MelodyCode:
    reader = BinaryReader(data, ByteOrder.BIG)
    if reader.size < COUNT_SIZE:
        raise FormatError("the BME is shorter than its header", code="truncated", where="the file header")

    count = reader.u32_at(0)
    starts = list(reader.unpack_at(COUNT_SIZE, f"{count}I"))
    melodies = MelodyCode(starts)
    begin = melodies.code_start
    if any(not begin <= start <= reader.size for start in starts):
        raise FormatError("a melody of the BME starts outside its code", code="bad-offset")

    melodies.code = reader.bytes_at(begin, reader.size - begin)
    return melodies


def write_table(table: MelodyTable) -> bytes:
    count = len(table.params)
    if len(table.names) != count:
        raise FormatError("every melody of a BMT has a name", code="bad-count")

    params_at = TABLE_HEADER_SIZE
    names_at = params_at + count * PARAMS_SIZE
    header = b"".join(value.to_bytes(4, "big") for value in (count, params_at, names_at, 0))

    params = b"".join(
        bytes((each.priority, each.chord_volume, each.unknown_0x02, each.unknown_0x03))
        + each.unknown_0x04.to_bytes(2, "big")
        + bytes((each.unknown_0x06, each.unknown_0x07))
        for each in table.params
    )

    place = names_at + count * OFFSET_SIZE
    offsets, strings = [], bytearray()
    for name in table.names:
        offsets.append(place + len(strings))
        strings += name.encode("ascii") + b"\0"

    stored = b"".join(offset.to_bytes(4, "big") for offset in offsets)
    data = header + params + stored + bytes(strings)
    return data.ljust(align_up(len(data), ALIGNMENT), b"\0")


def write_code(melodies: MelodyCode) -> bytes:
    count = len(melodies.starts).to_bytes(4, "big")
    starts = b"".join(start.to_bytes(4, "big") for start in melodies.starts)
    return count + starts + melodies.code
