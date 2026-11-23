"""Read and write NintendoWare sound-archive blocks.

read() loads the header and the INFO and STRG tables. write() assembles those tables with file payloads.
Family-specific model code controls the archive contents and output versions.
"""

from dataclasses import dataclass, field

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, Parts
from pysar_core.errors import FormatError
from pysar_core.formats.nw.common import (
    BLOCK_HEADER_SIZE,
    NULL_OFFSET,
    NULL_SIZE,
    ElementType,
    FileHeader,
    block_body,
    check_block,
    check_block_types,
    family_of,
    point_sized_reference,
    write_block,
    write_file_header,
)
from pysar_core.formats.nw.sar.info import OPTION_STRING_ID, InfoBlock, has_prefetch_room, with_pointed_options
from pysar_core.formats.nw.sar.strg import build_trie, read_strings, write_strings
from pysar_core.formats.nw.sar.versions import PLATFORM_VERSIONS, PREFETCH_FILE_IDS, VERSIONS
from pysar_core.formats.string_trie import StringTrie
from pysar_core.platform import Family, Platform
from pysar_core.versions import Version

KIND = "SAR"

BLOCK_TYPES = (ElementType.SAR_STRING_BLOCK, ElementType.SAR_INFO_BLOCK, ElementType.SAR_FILE_BLOCK)

FILE_ALIGNMENT = 0x20
FIRST_FILE = 0x20


@dataclass(slots=True)
class SoundArchive:
    strings: list[str] | None = field(default_factory=list)

    trie: StringTrie = field(default_factory=lambda: StringTrie.build([]))
    info: InfoBlock = field(default_factory=InfoBlock)

    file_data: bytes | bytearray | memoryview | Parts = bytes(FIRST_FILE - BLOCK_HEADER_SIZE)

    cut_file_block_size: int | None = None

    prefetch_room: bool = False
    platform: Platform = Platform.THREE_DS
    version: Version = VERSIONS[Family.CTR].newest

    def name(self, options: dict[int, int]) -> str | None:
        string_id = options.get(OPTION_STRING_ID)
        if string_id is None or self.strings is None:
            return None

        if not 0 <= string_id < len(self.strings):
            count = len(self.strings)
            raise FormatError(f"reference to string {string_id}, but there are only {count}", code="bad-reference")

        return self.strings[string_id]


ANY_CUT = 0xFFFFFFFF


def read(data: Buffer) -> SoundArchive:
    reader = BinaryReader(data)
    header = FileHeader.read(reader, KIND, unstored=ANY_CUT)
    header.require_version(PLATFORM_VERSIONS)
    check_block_types(header, BLOCK_TYPES)
    archive = SoundArchive(platform=header.platform, version=header.version)

    strings_block = header.find_block(ElementType.SAR_STRING_BLOCK)
    if strings_block is None:
        archive.strings = None
    else:
        strings = block_body(reader, strings_block, "STRG")
        archive.strings, archive.trie = read_strings(strings, 0)

    info_block = header.require_block(ElementType.SAR_INFO_BLOCK)
    info = block_body(reader, info_block, "INFO")
    archive.prefetch_room = has_prefetch_room(info, 0, header.version)
    layout = PREFETCH_FILE_IDS.layout_with(header.version, archive.prefetch_room)
    archive.info = InfoBlock.read(info, 0, version=layout)

    file_block = header.require_block(ElementType.SAR_FILE_BLOCK)
    body = check_block(reader, file_block, "FILE")
    stored = min(file_block.size, reader.size - file_block.offset)
    archive.file_data = memoryview(reader.data)[body : file_block.offset + stored]
    if stored < file_block.size:
        archive.cut_file_block_size = file_block.size

    return archive


def write(archive: SoundArchive) -> bytes:
    return bytes(write_parts(archive))


def write_parts(archive: SoundArchive) -> Parts:
    version = archive.version.of(family_of(archive.platform))
    info = with_pointed_options(archive.info, version)
    writer = BinaryWriter(archive.platform.byte_order)
    block_count = len(BLOCK_TYPES)
    header = write_file_header(writer, archive.platform, KIND, version, block_count)
    slots = dict(zip(BLOCK_TYPES, header.blocks, strict=True))
    file_slot = slots[ElementType.SAR_FILE_BLOCK]

    strings_slot = slots[ElementType.SAR_STRING_BLOCK]
    if archive.strings is None:
        type_id = ElementType.SAR_STRING_BLOCK
        point_sized_reference(writer, strings_slot, type_id, 0, NULL_OFFSET, NULL_SIZE)
    else:
        with write_block(writer, slots, ElementType.SAR_STRING_BLOCK, "STRG"):
            trie = build_trie(archive.strings, info)
            write_strings(writer, archive.strings, trie)

    with write_block(writer, slots, ElementType.SAR_INFO_BLOCK, "INFO"):
        layout = PREFETCH_FILE_IDS.layout_with(version, archive.prefetch_room)
        info.write(writer, version=layout)

    file_start = writer.pos
    file_size = archive.cut_file_block_size
    if file_size is None:
        file_size = BLOCK_HEADER_SIZE + len(archive.file_data)

    writer.write(b"FILE")
    writer.u32(file_size)
    point_sized_reference(writer, file_slot, ElementType.SAR_FILE_BLOCK, 0, file_start, file_size)
    writer.fill(header.file_size, file_start + file_size)
    writer.attach(archive.file_data)
    return writer.parts()
