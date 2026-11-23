"""Read and write JAudio2 sound-name tables.

read() exposes names in their section and group order. write() emits the supported BSTN layout.
The corresponding BST table supplies sound settings and IDs.
"""

from dataclasses import dataclass, field

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, Slot
from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.formats.jaudio.common import ALIGNMENT, OFFSET_SIZE
from pysar_core.platform import ByteOrder

MAGIC = b"BSTN"
VERSION = 1
HEADER_FORMAT = "4s4sB3sI16s"
HEADER_SIZE = 0x20
NAME_ENCODING = "ascii"


@dataclass(slots=True)
class NameGroup:
    name: str = ""
    names: list[str] = field(default_factory=list)


@dataclass(slots=True)
class NameSection:
    name: str = ""
    groups: list[NameGroup] = field(default_factory=list)


@dataclass(slots=True)
class Bstn:
    sections: list[NameSection] = field(default_factory=list)

    def name(self, section: int, group: int, index: int) -> str:
        return self.sections[section].groups[group].names[index]


def is_bstn(data: Buffer) -> bool:
    return bytes(data[: len(MAGIC)]) == MAGIC


def read(data: Buffer, *, check: bool = True) -> Bstn:
    if not is_bstn(data):
        raise FormatError("not a BSTN: it doesn't start with BSTN", code="bad-magic", where="the file header")

    reader = BinaryReader(data, ByteOrder.BIG)
    header = reader.unpack_at(0, HEADER_FORMAT)
    _, reserved, version, reserved_2, root, reserved_3 = header
    if version != VERSION:
        raise UnsupportedError(f"bstns of version {version} aren't supported", code="unknown-version")

    if any(reserved + reserved_2 + reserved_3):
        raise UnsupportedError(
            "bstns with reserved bytes that aren't zero aren't supported", code="bad-value", where="the file header"
        )

    bstn = Bstn()
    for section_offset in _read_offsets(reader, root):
        group_count, name_offset = reader.unpack_at(section_offset, "II")
        section = NameSection(reader.cstring_at(name_offset, NAME_ENCODING))
        groups = reader.unpack_records_at(section_offset + 2 * OFFSET_SIZE, "I", group_count)
        for (group_offset,) in groups:
            section.groups.append(_read_group(reader, group_offset))

        bstn.sections.append(section)

    if check and write(bstn) != bytes(data):
        raise UnsupportedError("bstns laid out otherwise aren't supported")

    return bstn


def _read_group(reader: BinaryReader, offset: int) -> NameGroup:
    count, name_offset = reader.unpack_at(offset, "II")
    group = NameGroup(reader.cstring_at(name_offset, NAME_ENCODING))
    names = reader.unpack_records_at(offset + 2 * OFFSET_SIZE, "I", count)
    group.names = [reader.cstring_at(name, NAME_ENCODING) for (name,) in names]
    return group


def _read_offsets(reader: BinaryReader, position: int) -> list[int]:
    count = reader.u32_at(position)
    records = reader.unpack_records_at(position + OFFSET_SIZE, "I", count)
    return [offset for (offset,) in records]


def check_layout(data: Buffer) -> None:
    read(data)


def write(bstn: Bstn) -> bytes:
    writer = BinaryWriter(ByteOrder.BIG)
    header = (MAGIC, bytes(4), VERSION, bytes(3), HEADER_SIZE, bytes(16))
    writer.pack(HEADER_FORMAT, *header)

    writer.u32(len(bstn.sections))
    section_slots = [writer.reserve("I") for _ in bstn.sections]
    names: list[tuple[str, Slot]] = []
    group_slots = []
    for section, slot in zip(bstn.sections, section_slots, strict=True):
        writer.fill(slot, writer.pos)
        writer.u32(len(section.groups))
        names.append((section.name, writer.reserve("I")))
        group_slots += [(group, writer.reserve("I")) for group in section.groups]

    group_names: dict[int, list[tuple[str, Slot]]] = {}
    for group, slot in group_slots:
        writer.fill(slot, writer.pos)
        writer.u32(len(group.names))
        own = [(group.name, writer.reserve("I"))]
        own += [(name, writer.reserve("I")) for name in group.names]
        group_names[id(group)] = own

    section_names = iter(names)
    for section in bstn.sections:
        ordered = [next(section_names)]
        for group in section.groups:
            ordered += group_names[id(group)]

        for name, slot in ordered:
            writer.fill(slot, writer.pos)
            writer.cstring(name, NAME_ENCODING)

    writer.align(ALIGNMENT)
    return writer.getvalue()
