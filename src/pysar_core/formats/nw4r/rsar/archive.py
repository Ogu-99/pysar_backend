"""Read and write the blocks of Wii sound archives.

read() combines RSAR headers with INFO and SYMB records. write() places those blocks alongside embedded files.
Beta-specific records are handled by the sibling beta module.
"""

from dataclasses import dataclass, field, replace

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, Parts, Slot
from pysar_core.binary.structs import Struct, offset_of
from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.formats.nw4r.file_layout import (
    BLOCK_HEADER_SIZE,
    FileHeader,
    check_block,
    check_block_layout,
    fill_block_directory,
    read_block_directory,
    reserve_block_directory,
    write_block,
    write_file_header,
)
from pysar_core.formats.nw4r.references import DataRef
from pysar_core.formats.nw4r.rsar.beta import BetaGroupInfo, BetaGroupTable, BetaInfo, read_beta_info, to_beta_info
from pysar_core.formats.nw4r.rsar.info import (
    NO_STRING,
    BankInfo,
    CompactPath,
    FileInfo,
    GroupInfo,
    GroupTable,
    Info,
    PlayerInfo,
    SoundArchivePlayerInfo,
    SoundCommonInfo,
    from_sound_entry,
    to_sound_entry,
)
from pysar_core.formats.nw4r.rsar.symb import read_symb, write_symb
from pysar_core.formats.nw4r.rsar.versions import BETAS, RELEASES, SDK_LAYOUT, VERSIONS
from pysar_core.formats.string_trie import StringTrie
from pysar_core.versions import Version

MAGIC = "RSAR"

HEADER_SIZE = 0x40
BLOCK_COUNT = 3
BLOCK_ALIGNMENT = 0x20
FILE_PADDING = 0x18
FILE_ALIGNMENT = 0x20


@dataclass(slots=True)
class ArchiveLayout:
    compact_paths: bool = False
    aligned_tries: bool = False


@dataclass(slots=True)
class Rsar:
    version: Version = VERSIONS.newest
    strings: list[str] = field(default_factory=list)

    tries: dict[str, StringTrie] = field(default_factory=dict)
    sounds: list[SoundCommonInfo] = field(default_factory=list)
    banks: list[BankInfo] = field(default_factory=list)
    players: list[PlayerInfo] = field(default_factory=list)
    files: list[FileInfo] = field(default_factory=list)
    groups: list[GroupInfo] = field(default_factory=list)

    player_info: SoundArchivePlayerInfo = field(default_factory=SoundArchivePlayerInfo)

    file_data: bytes | bytearray | memoryview | Parts = b""
    layout: ArchiveLayout = field(default_factory=ArchiveLayout)

    def name(self, string_id: int) -> str | None:
        if string_id == NO_STRING:
            return None

        if not 0 <= string_id < len(self.strings):
            count = len(self.strings)
            raise FormatError(f"reference to string {string_id}, but there are only {count}")

        return self.strings[string_id]


def supports(version: Version) -> bool:
    return version in BETAS or version in RELEASES


def _check_supported(version: Version) -> None:
    if not supports(version):
        betas = ", ".join(str(beta) for beta in BETAS)
        raise UnsupportedError(f"rsar version {version} is not supported, only {betas} and {RELEASES}")


def read(data: Buffer) -> Rsar:
    reader = BinaryReader(data)
    header = FileHeader.read(reader, MAGIC, VERSIONS)
    _check_supported(header.version)
    symb_block, info_block, file_block = read_block_directory(reader, header, BLOCK_COUNT)

    rsar = Rsar(version=header.version)

    if not symb_block.offset:
        raise FormatError("rsar requires a SYMB section")

    check_block(reader, symb_block, "SYMB")
    check_block(reader, info_block, "INFO")
    check_block(reader, file_block, "FILE")

    check_block_layout(header, [symb_block, info_block, file_block])
    symbol_reader = BinaryReader(reader.view_at(0, symb_block.offset + symb_block.size))
    read_symb(symbol_reader, symb_block.body, rsar)

    info_reader = BinaryReader(reader.view_at(0, info_block.offset + info_block.size))
    if SDK_LAYOUT.available_in(rsar.version):
        _read_info(info_reader, info_block.body, rsar)
    else:
        read_beta_info(info_reader, info_block.body, rsar)

    for group in rsar.groups:
        group.offset -= file_block.offset
        group.wave_data_offset -= file_block.offset

    body_size = file_block.size - BLOCK_HEADER_SIZE
    rsar.file_data = reader.view_at(file_block.body, body_size)
    return rsar


def _read_info(reader: BinaryReader, body: int, rsar: Rsar) -> None:
    info = Info.read(reader, body, base=body, version=rsar.version)
    rsar.sounds = [from_sound_entry(entry, rsar.version) for entry in info.sound_table]
    rsar.banks = info.bank_table
    rsar.players = info.player_table
    rsar.files = info.file_table
    rsar.groups = info.group_table
    rsar.player_info = info.sound_archive_player_info

    for file in rsar.files:
        if isinstance(file.ext_file_path, CompactPath):
            rsar.layout.compact_paths = True
            file.ext_file_path = str(file.ext_file_path)


def write(rsar: Rsar) -> bytes:
    return bytes(write_parts(rsar))


def write_parts(rsar: Rsar) -> Parts:
    _check_supported(rsar.version)
    writer = BinaryWriter()
    file_size = write_file_header(writer, MAGIC, rsar.version, VERSIONS, HEADER_SIZE, BLOCK_COUNT)

    block_directory = reserve_block_directory(writer, BLOCK_COUNT)
    writer.align(HEADER_SIZE)

    with write_block(writer, "SYMB", BLOCK_ALIGNMENT) as symb_block:
        write_symb(writer, symb_block.body, rsar)

    with write_block(writer, "INFO", BLOCK_ALIGNMENT) as info_block:
        _write_info(writer, info_block.body, rsar)

    _patch_group_offsets(writer, info_block.body, rsar, writer.pos)
    with write_block(writer, "FILE") as file_block:
        writer.attach(rsar.file_data)

    fill_block_directory(writer, block_directory, [symb_block, info_block, file_block])
    writer.fill(file_size, writer.pos)
    return writer.parts()


def _write_info(writer: BinaryWriter, body: int, rsar: Rsar) -> None:
    groups = [replace(group, offset=0, wave_data_offset=0) for group in rsar.groups]
    info: Info | BetaInfo

    if SDK_LAYOUT.available_in(rsar.version):
        sounds = [to_sound_entry(sound, rsar.version) for sound in rsar.sounds]
        files = [_with_compact_file_path(file, rsar.layout) for file in rsar.files]
        info = Info(sounds, rsar.banks, rsar.players, files, groups, rsar.player_info)
    else:
        info = to_beta_info(rsar, groups)

    info.write(writer, base=body, version=rsar.version)


def _with_compact_file_path(file: FileInfo, layout: ArchiveLayout) -> FileInfo:
    path = file.ext_file_path
    if path is None or not layout.compact_paths:
        return file

    if file.file_pos_table == [] and len(path) % 4 == 0:
        return replace(file, ext_file_path=CompactPath(path))

    return file


def _patch_group_offsets(writer: BinaryWriter, info_body: int, rsar: Rsar, file_block_offset: int) -> None:
    reader = BinaryReader(writer.data)
    group_struct: type[Struct]

    if SDK_LAYOUT.available_in(rsar.version):
        group_struct = GroupInfo
        table_ref = DataRef.read(reader, info_body + offset_of(Info, "group_table"))
        entries = GroupTable.read(reader, info_body + table_ref.value).entries
        positions = [reference.value for reference in entries]
    else:
        group_struct = BetaGroupInfo
        table_offset = reader.u32_at(info_body + offset_of(BetaInfo, "group_table"))
        positions = BetaGroupTable.read(reader, info_body + table_offset).entries

    offset_field = offset_of(group_struct, "offset")
    wave_data_field = offset_of(group_struct, "wave_data_offset")
    for position, group in zip(positions, rsar.groups, strict=True):
        start = info_body + position
        writer.fill(Slot(start + offset_field, "I"), file_block_offset + group.offset)
        wave_data = Slot(start + wave_data_field, "I")
        writer.fill(wave_data, file_block_offset + group.wave_data_offset)
