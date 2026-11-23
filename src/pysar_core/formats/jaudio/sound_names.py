"""Read and write names attached to JAudio sound IDs.

read() loads the supported sound-name table. write() encodes its identifiers and text.
Game-profile discovery decides when an archive uses this companion format.
"""

from dataclasses import dataclass, field
from typing import Annotated

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, align_up
from pysar_core.binary.structs import Reserved, Struct, size_of, u16, u32
from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.formats.jaudio.common import ALIGNMENT, FixedName
from pysar_core.formats.jaudio.sound_table import CATEGORY_COUNT
from pysar_core.platform import ByteOrder

NAME_SIZE = 28

NO_NAME = "(not named)"
NUMBER_WIDTH = 2


class _Header(Struct, size=0x10):
    padding = Reserved(12)
    count: u32 = 0


class CategoryName(Struct, size=0x20):
    name: Annotated[str, FixedName(NAME_SIZE)] = ""
    count: u16 = 0
    first: u16 = 0

    def label(self) -> str:
        number, _, rest = self.name.strip().partition(" ")
        return rest if number.isdigit() and rest else self.name.strip()


class SoundName(Struct, size=0x20):
    name: Annotated[str, FixedName(NAME_SIZE)] = ""
    sound_id: u32 = 0


HEADER_SIZE = size_of(_Header)
RECORD_SIZE = size_of(SoundName)


@dataclass(slots=True)
class SoundNames:
    categories: list[CategoryName] = field(default_factory=list)
    sounds: list[SoundName] = field(default_factory=list)


def category_name(number: int, name: str | None) -> str:
    return f"{number:>{NUMBER_WIDTH}} {name or NO_NAME}"


def read(data: Buffer) -> SoundNames:
    reader = BinaryReader(data, ByteOrder.BIG)
    if reader.size < HEADER_SIZE:
        raise FormatError("too short for the names of a sound table", code="truncated", where="the file header")

    count = _Header.read(reader, 0).count
    end = HEADER_SIZE + (CATEGORY_COUNT + count) * RECORD_SIZE
    if end > reader.size:
        raise FormatError(f"expected {count} sounds, but it was less", code="truncated")

    names = SoundNames()
    for index in range(CATEGORY_COUNT):
        offset = HEADER_SIZE + index * RECORD_SIZE
        names.categories.append(CategoryName.read(reader, offset))

    first = HEADER_SIZE + CATEGORY_COUNT * RECORD_SIZE
    for index in range(count):
        names.sounds.append(SoundName.read(reader, first + index * RECORD_SIZE))

    rest = reader.view_at(end, reader.size - end)
    if reader.size != align_up(end, ALIGNMENT) or any(rest):
        raise UnsupportedError(
            "names of sound tables with data after them aren't supported", offset=end, code="bad-layout"
        )

    return names


def write(names: SoundNames) -> bytes:
    if len(names.categories) != CATEGORY_COUNT:
        raise FormatError(
            f"a sound table has {CATEGORY_COUNT} categories to name, not {len(names.categories)}", code="bad-count"
        )

    writer = BinaryWriter(ByteOrder.BIG)
    _Header(count=len(names.sounds)).write(writer)
    for category in names.categories:
        category.write(writer)

    for sound in names.sounds:
        sound.write(writer)

    writer.align(ALIGNMENT)
    return writer.getvalue()
