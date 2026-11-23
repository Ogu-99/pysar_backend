"""Read and write JAudio2 BAA initialization archives.

read() retains tagged commands and the resources they reference. write() emits the supported command and payload
layout. Embedded BAA collections are unpacked into their individual initialization archives.
"""

import struct
from collections.abc import Iterator
from dataclasses import dataclass, field

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, align_up
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats.jaudio import bsft, ibnk, ibnk0, wsys
from pysar_core.formats.jaudio.common import ALIGNMENT, OFFSET_SIZE, TAG_SIZE
from pysar_core.platform import ByteOrder

MAGIC = b"AA_<"
END = b">_AA"
COLLECTION = b"baac"

COMMANDS: dict[bytes, tuple[str, ...]] = {
    b"ws  ": ("value", "file", "value"),
    b"bnk ": ("value", "file"),
    b"bst ": ("start", "end"),
    b"bstn": ("start", "end"),
    b"bsc ": ("start", "end"),
    b"bms ": ("value", "start", "end"),
    b"bmsa": ("value",),
    b"dsqb": ("value",),
    b"bsft": ("file",),
    b"vbnk": ("value", "value"),
    b"bl_<": ("value", "value"),
    b">_bl": (),
    b"sect": ("byte", "byte", "byte", "byte"),
    COLLECTION: ("start", "end"),
}
_FORMATS = {"value": "I", "file": "I", "start": "I", "end": "I", "byte": "B"}
OWN_NUMBERS = ("value", "byte")

SIZE_OFFSET = 4
FILE_TAGS = {b"ws  ": wsys.MAGIC, b"bnk ": ibnk.MAGIC, b"bsft": bsft.MAGIC}


@dataclass(slots=True)
class BaaCommand:
    tag: bytes
    values: tuple[int, ...] = ()
    data: bytes | memoryview | None = None
    rank: int | None = None
    aligned: bool = False
    archives: list["Baa"] | None = None

    @property
    def has_file(self) -> bool:
        return any(kind in ("file", "start") for kind in COMMANDS[self.tag])


@dataclass(slots=True)
class Baa:
    commands: list[BaaCommand] = field(default_factory=list)

    def files_of(self, tag: bytes) -> list[BaaCommand]:
        return [command for command in self.commands if command.tag == tag]

    def all_commands(self) -> Iterator[BaaCommand]:
        for command in self.commands:
            yield command
            for archive in command.archives or ():
                yield from archive.all_commands()


def is_baa(data: Buffer) -> bool:
    return bytes(data[: len(MAGIC)]) == MAGIC


def read(data: Buffer, *, origin: int = 0, trailing: bool = False) -> Baa:
    if not is_baa(data):
        raise FormatError("not a BAA: it doesn't start with AA_<", code="bad-magic", where="the file header")

    reader = BinaryReader(data, ByteOrder.BIG)
    commands = []
    position = len(MAGIC)
    while True:
        tag = reader.bytes_at(position, TAG_SIZE)
        if tag == END:
            break

        kinds = COMMANDS.get(tag)
        if kinds is None:
            raise UnsupportedError(f"baa commands {tag!r} aren't supported", offset=position)

        numbers = reader.unpack_at(position + TAG_SIZE, _numbers_format(kinds))
        commands.append(_read_command(reader, tag, kinds, numbers, position))
        position += _command_size(kinds)

    baa = Baa(commands)
    _place(baa, position + len(END), origin)
    for command in commands:
        if command.tag == COLLECTION:
            command.archives = _read_collection(command, origin)

    _check_layout(reader, baa, origin, trailing)
    return baa


def _read_command(
    reader: BinaryReader, tag: bytes, kinds: tuple[str, ...], numbers: tuple[int, ...], position: int
) -> BaaCommand:
    pairs = list(zip(kinds, numbers, strict=True))
    values = tuple(number for kind, number in pairs if kind in OWN_NUMBERS)
    named = dict(pairs)
    if "start" in named:
        start, end = named["start"], named["end"]
        if end < start:
            raise FormatError(f"the BAA command {tag!r} ends before it starts", offset=position, code="bad-offset")

        return BaaCommand(tag, values, reader.view_at(start, end - start), rank=start)

    if "file" not in named:
        return BaaCommand(tag, values)

    start = named["file"]
    file_tag = FILE_TAGS[tag]
    if reader.bytes_at(start, TAG_SIZE) != file_tag:
        raise FormatError(
            f"the BAA command {tag!r} doesn't point at a {file_tag.decode()}", offset=start, code="bad-magic"
        )

    size = _file_size(reader, tag, start)
    return BaaCommand(tag, values, reader.view_at(start, size), rank=start)


def _file_size(reader: BinaryReader, tag: bytes, start: int) -> int:
    if tag == b"bsft":
        return bsft.size_of(reader.view_at(start, reader.size - start))

    size = reader.u32_at(start + SIZE_OFFSET)
    if tag == b"bnk ":
        header = reader.view_at(start, ibnk.HEADER_SIZE)
        if ibnk0.version_of(header) == ibnk.VERSION:
            size += ibnk.SIZE_BIAS

    return size


def _place(baa: Baa, list_end: int, origin: int) -> None:
    files = sorted(
        (command for command in baa.commands if command.data is not None), key=lambda command: command.rank or 0
    )
    position = list_end
    for command in files:
        start = command.rank or 0
        aligned = align_up(origin + position, ALIGNMENT) - origin
        command.aligned = start != position and start == aligned
        position = start + align_up(len(command.data or b""), ALIGNMENT)


def _read_collection(command: BaaCommand, origin: int) -> list[Baa]:
    data = command.data or b""
    reader = BinaryReader(data, ByteOrder.BIG)
    count = reader.u32_at(0)
    records = reader.unpack_records_at(OFFSET_SIZE, "I", count)
    starts = [start for (start,) in records]
    ends = [*starts[1:], len(data)]
    archives = []
    base = origin + (command.rank or 0)
    for index, (start, end) in enumerate(zip(starts, ends, strict=True)):
        if not start <= end <= len(data):
            raise FormatError("a BAA of the collection is out of it", offset=start, code="bad-offset")

        view = reader.view_at(start, end - start)
        last = index == len(starts) - 1
        archives.append(read(view, origin=base + start, trailing=last))

    return archives


def _check_layout(reader: BinaryReader, baa: Baa, origin: int, trailing: bool) -> None:
    written = write(baa, origin=origin)
    size = len(written)
    if size > reader.size or reader.view_at(0, size) != written:
        raise UnsupportedError("baas laid out otherwise aren't supported")

    rest = reader.size - size
    if rest and (not trailing or reader.view_at(size, rest) != bytes(rest)):
        raise UnsupportedError("baas with data after their files aren't supported", code="bad-layout")


def write(baa: Baa, *, origin: int = 0) -> bytes:
    head, placed, size = _layout(baa, origin)
    writer = BinaryWriter(ByteOrder.BIG)
    writer.write(head)
    for start, data in placed:
        writer.zeros(start - writer.pos)
        writer.write(data)

    writer.zeros(size - writer.pos)
    return writer.getvalue()


def _layout(baa: Baa, origin: int) -> tuple[bytes, list[tuple[int, Buffer]], int]:
    list_size = len(MAGIC) + len(END)
    for command in baa.commands:
        kinds = COMMANDS.get(command.tag)
        if kinds is None:
            raise WriteError(f"baas have no command {command.tag!r}")

        list_size += _command_size(kinds)

    files = []
    for index, command in enumerate(baa.commands):
        if not command.has_file:
            if command.data is not None or command.archives is not None:
                raise WriteError(f"the BAA command {command.tag!r} has no file")
        elif command.data is None and command.archives is None:
            raise WriteError(f"the BAA command {command.tag!r} needs a file")
        else:
            files.append((index, command))

    files.sort(key=lambda pair: (pair[1].rank is None, pair[1].rank or 0, pair[0]))
    position = list_size
    placed: list[tuple[int, Buffer]] = []
    spans: dict[int, tuple[int, int]] = {}
    for index, command in files:
        start = position
        if command.aligned:
            start = align_up(origin + start, ALIGNMENT) - origin

        data: Buffer = command.data or b""
        if command.archives is not None:
            data = _collection_data(command.archives, origin + start)

        placed.append((start, data))
        spans[index] = (start, start + align_up(len(data), ALIGNMENT))
        position = spans[index][1]

    writer = BinaryWriter(ByteOrder.BIG)
    writer.write(MAGIC)
    for index, command in enumerate(baa.commands):
        start, end = spans.get(index, (0, 0))
        _pack_command(writer, command, start, end)

    writer.write(END)
    placed.sort(key=lambda pair: pair[0])
    return writer.getvalue(), placed, align_up(position, ALIGNMENT)


def _collection_data(archives: list[Baa], origin: int) -> bytes:
    writer = BinaryWriter(ByteOrder.BIG)
    writer.u32(len(archives))
    slots = [writer.reserve("I") for _ in archives]
    for archive, slot in zip(archives, slots, strict=True):
        writer.fill(slot, writer.pos)
        writer.write(write(archive, origin=origin + writer.pos))

    return writer.getvalue()


def _pack_command(writer: BinaryWriter, command: BaaCommand, start: int, end: int) -> None:
    kinds = COMMANDS[command.tag]
    own = sum(kind in OWN_NUMBERS for kind in kinds)
    if len(command.values) != own:
        raise WriteError(f"the BAA command {command.tag!r} stores {own} numbers, not {len(command.values)}")

    values = iter(command.values)
    positions = {"file": start, "start": start, "end": end}
    numbers = [next(values) if kind in OWN_NUMBERS else positions[kind] for kind in kinds]
    writer.write(command.tag)
    writer.pack(_numbers_format(kinds), *numbers)


def _numbers_format(kinds: tuple[str, ...]) -> str:
    return "".join(_FORMATS[kind] for kind in kinds)


def _command_size(kinds: tuple[str, ...]) -> int:
    return TAG_SIZE + struct.calcsize(">" + _numbers_format(kinds))
