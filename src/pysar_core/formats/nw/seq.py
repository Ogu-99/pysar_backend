"""Read and write NintendoWare sequence files and labels.

read() retains sequence bytecode and named entry offsets. write() emits the supported DATA and LABL blocks.
The sequence package handles instruction decoding for the selected console dialect.
"""

from dataclasses import dataclass, field

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer
from pysar_core.binary.structs import size_of
from pysar_core.errors import FormatError
from pysar_core.formats.nw.common import (
    U32_SIZE,
    ElementType,
    FileHeader,
    Reference,
    block_body,
    check_block_types,
    point_reference,
    read_reference_table,
    reserve_reference,
    write_block,
    write_file_header,
)
from pysar_core.platform import Family, Platform
from pysar_core.versions import Version, VersionRange, by_platform, family_versions

KIND = "SEQ"
PLATFORM_VERSIONS = by_platform(
    {Family.CTR: VersionRange(Version(1, 0), Version(1, 1)), Family.CAFE: VersionRange(Version(0, 1), Version(0, 2))}
)
VERSIONS = family_versions(PLATFORM_VERSIONS)

BLOCK_TYPES = (ElementType.SEQ_DATA_BLOCK, ElementType.SEQ_LABEL_BLOCK)
LABEL_ALIGNMENT = 4


@dataclass(slots=True)
class Label:
    name: str
    offset: int


@dataclass(slots=True)
class Sequence:
    sequence_data: bytes | memoryview = b""
    labels: list[Label] = field(default_factory=list)
    platform: Platform = Platform.THREE_DS
    version: Version = VERSIONS[Family.CTR].newest


def read(data: Buffer) -> Sequence:
    reader = BinaryReader(data)
    header = FileHeader.read(reader, KIND)
    header.require_version(PLATFORM_VERSIONS)
    check_block_types(header, BLOCK_TYPES)
    data_block = header.require_block(ElementType.SEQ_DATA_BLOCK)
    label_block = header.require_block(ElementType.SEQ_LABEL_BLOCK)

    code = block_body(reader, data_block, "DATA")
    sequence_data = code.view_at(0, code.size)
    labels_reader = block_body(reader, label_block, "LABL")
    labels = []
    for reference in read_reference_table(labels_reader, 0):
        info = reference.resolve(0)
        if info is None or reference.type_id != ElementType.SEQ_LABEL_INFO:
            raise FormatError("a sequence label is missing", code="bad-offset")

        labels.append(_read_label(labels_reader, info))

    return Sequence(sequence_data, labels, header.platform, header.version)


def _read_label(reader: BinaryReader, offset: int) -> Label:
    position = Reference.read(reader, offset).target(0, ElementType.BYTE_STREAM)

    length_field = offset + size_of(Reference)
    length = reader.u32_at(length_field)
    name_data = reader.view_at(length_field + U32_SIZE, length + 1)
    name = BinaryReader(name_data).cstring()
    if len(name) != length:
        raise FormatError("a label's name doesn't have its length", offset=offset, code="bad-string")

    return Label(name, position)


def write(sequence: Sequence) -> bytes:
    writer = BinaryWriter(sequence.platform.byte_order)
    platform, version = sequence.platform, sequence.version
    header = write_file_header(writer, platform, KIND, version, len(BLOCK_TYPES))
    slots = dict(zip(BLOCK_TYPES, header.blocks, strict=True))

    with write_block(writer, slots, ElementType.SEQ_DATA_BLOCK, "DATA"):
        writer.write(sequence.sequence_data)

    with write_block(writer, slots, ElementType.SEQ_LABEL_BLOCK, "LABL"):
        table = writer.pos
        writer.u32(len(sequence.labels))
        references = [reserve_reference(writer) for _ in sequence.labels]
        for label, reference in zip(sequence.labels, references, strict=True):
            writer.align(LABEL_ALIGNMENT, base=table)
            point_reference(writer, reference, ElementType.SEQ_LABEL_INFO, table)
            _write_label(writer, label)

    writer.fill(header.file_size, writer.pos)
    return writer.getvalue()


def _write_label(writer: BinaryWriter, label: Label) -> None:
    Reference(ElementType.BYTE_STREAM, label.offset).write(writer)
    writer.u32(len(label.name))
    writer.cstring(label.name)
