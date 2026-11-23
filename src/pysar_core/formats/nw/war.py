"""Read and write NintendoWare wave archives.

read() exposes embedded wave payloads in index order. write() emits the archive's offset table and file block.
The wav module owns the format of each embedded wave.
"""

from dataclasses import dataclass, field

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer
from pysar_core.errors import FormatError
from pysar_core.formats.nw.common import (
    BLOCK_HEADER_SIZE,
    ElementType,
    FileHeader,
    SizedReference,
    aligned_starts,
    block_body,
    check_block_types,
    read_sized_reference_table,
    write_block,
    write_file_header,
)
from pysar_core.platform import Family, Platform
from pysar_core.versions import Version, VersionRange, by_platform, family_versions

KIND = "WAR"
PLATFORM_VERSIONS = by_platform(
    {Family.CTR: VersionRange(Version(1, 0), Version(1, 0)), Family.CAFE: VersionRange(Version(0, 1), Version(0, 1))}
)
VERSIONS = family_versions(PLATFORM_VERSIONS)

BLOCK_TYPES = (ElementType.WAR_INFO_BLOCK, ElementType.WAR_FILE_BLOCK)
WAVE_ALIGNMENT = 0x20
FIRST_WAVE = 0x20


@dataclass(slots=True)
class WaveArchive:
    waves: list[bytes | memoryview] = field(default_factory=list)
    platform: Platform = Platform.THREE_DS
    version: Version = VERSIONS[Family.CTR].newest


def read(data: Buffer) -> WaveArchive:
    reader = BinaryReader(data)
    header = FileHeader.read(reader, KIND)
    header.require_version(PLATFORM_VERSIONS)
    check_block_types(header, BLOCK_TYPES)
    info_block = header.require_block(ElementType.WAR_INFO_BLOCK)
    file_block = header.require_block(ElementType.WAR_FILE_BLOCK)

    table = read_sized_reference_table(block_body(reader, info_block, "INFO"), 0)
    files = block_body(reader, file_block, "FILE")
    waves: list[bytes | memoryview] = []
    for reference in table:
        start = reference.resolve(0)
        if start is None:
            raise FormatError("a wave of the wave archive is missing", code="bad-offset")

        waves.append(files.view_at(start, reference.size))

    return WaveArchive(waves, header.platform, header.version)


def write(archive: WaveArchive) -> bytes:
    writer = BinaryWriter(archive.platform.byte_order)
    platform, version = archive.platform, archive.version
    header = write_file_header(writer, platform, KIND, version, len(BLOCK_TYPES))
    slots = dict(zip(BLOCK_TYPES, header.blocks, strict=True))
    sizes = [len(wave) for wave in archive.waves]
    starts = aligned_starts(sizes, FIRST_WAVE, WAVE_ALIGNMENT)

    with write_block(writer, slots, ElementType.WAR_INFO_BLOCK, "INFO"):
        writer.u32(len(archive.waves))
        for start, wave in zip(starts, archive.waves, strict=True):
            SizedReference(ElementType.BYTE_STREAM, start, len(wave)).write(writer)

    with write_block(writer, slots, ElementType.WAR_FILE_BLOCK, "FILE", padded=False):
        body = writer.pos
        for start, wave in zip(starts, archive.waves, strict=True):
            writer.zeros(body + start - writer.pos)
            writer.write(wave)

        writer.zeros(max(0, body + FIRST_WAVE - BLOCK_HEADER_SIZE - writer.pos))

    writer.fill(header.file_size, writer.pos)
    return writer.getvalue()
