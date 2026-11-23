"""Read Nintendo DS cartridge headers and filesystems.

read() constructs a Rom model containing files and executable sections. Header records retain cartridge settings
needed by the writer. File IDs follow the stored allocation table.
"""

from dataclasses import dataclass, field
from typing import Annotated, Any

from pysar_core.binary import BinaryReader, Buffer
from pysar_core.binary.structs import Kind, Padding, ReadContext, Struct, WriteContext, offset_of, size_of, u8, u16, u32
from pysar_core.errors import FormatError, NotFoundError, UnsupportedError, WriteError
from pysar_core.formats.nitro import sdat
from pysar_core.platform import ByteOrder

DIRECTORY_IDS = 0xF000
MAX_DIRECTORIES = 0x1000
SEPARATOR = "/"

END_OF_SUB_TABLE = 0x00
DIRECTORY_FLAG = 0x80
NAME_LENGTH_MASK = 0x7F

LOGO_CHECKSUM = 0xCF56
CRC16_POLYNOMIAL = 0xA001
CRC16_INITIAL = 0xFFFF
BYTE_VALUES = 0x100
BYTE_MASK = 0xFF
BITS_PER_BYTE = 8

SOUND_ARCHIVE_SIGNATURE = sdat.MAGIC.encode("ascii")

TITLE_SIZE = 12
GAME_CODE_SIZE = 4
MAKER_CODE_SIZE = 2

DSI_UNIT_FLAG = 0x02

DSI_FLAGS_OFFSET = 0x1BF
HEADER_RSA_FLAG = 0x40


class _Text(Kind):
    def __init__(self, size: int) -> None:
        self.size = size

    @property
    def format(self) -> str:
        return f"{self.size}s"

    def decode(self, context: ReadContext, values: tuple[Any, ...], offset: int) -> Any:
        (raw,) = values
        try:
            return raw.rstrip(b"\0").decode("ascii")
        except UnicodeDecodeError as error:
            raise FormatError("the text isn't ASCII", offset=offset, code="bad-string") from error

    def encode(self, context: WriteContext, value: Any, offset: int) -> tuple[Any, ...]:
        try:
            raw = value.encode("ascii")
        except UnicodeEncodeError as error:
            raise WriteError(f"text {value!r} cannot be encoded as ASCII") from error

        if len(raw) > self.size:
            raise WriteError(f"text {value!r} exceeds the {self.size}-byte field")

        return (raw,)


class RomHeader(Struct, size=0x180):
    game_title: Annotated[str, _Text(TITLE_SIZE)] = ""
    game_code: Annotated[str, _Text(GAME_CODE_SIZE)] = ""
    maker_code: Annotated[str, _Text(MAKER_CODE_SIZE)] = ""
    unit_code: u8 = 0
    encryption_seed_select: u8 = 0

    device_capacity: u8 = 0
    padding = Padding(8)
    nds_region: u8 = 0
    rom_version: u8 = 0
    autostart: u8 = 0
    arm9_rom_offset: u32 = 0
    arm9_entry_address: u32 = 0
    arm9_ram_address: u32 = 0
    arm9_size: u32 = 0
    arm7_rom_offset: u32 = 0
    arm7_entry_address: u32 = 0
    arm7_ram_address: u32 = 0
    arm7_size: u32 = 0
    fnt_offset: u32 = 0
    fnt_size: u32 = 0
    fat_offset: u32 = 0
    fat_size: u32 = 0
    arm9_overlay_offset: u32 = 0
    arm9_overlay_size: u32 = 0
    arm7_overlay_offset: u32 = 0
    arm7_overlay_size: u32 = 0
    # Values written to cartridge control register 0x040001A4 for normal and KEY1 commands.
    normal_commands_setting: u32 = 0
    key1_commands_setting: u32 = 0
    # Offset of the icon and title data. Zero means absent.
    icon_title_offset: u32 = 0
    secure_area_checksum: u16 = 0
    secure_area_delay: u16 = 0
    arm9_auto_load_list_hook: u32 = 0
    arm7_auto_load_list_hook: u32 = 0
    secure_area_disable: Annotated[tuple[u8, ...], 8] = (0,) * 8
    total_used_rom_size: u32 = 0
    rom_header_size: u32 = 0
    padding = Padding(12)
    # End of ROM data in cartridge NAND memory. Stored in 128 KiB units.
    nand_end_of_rom_area: u16 = 0
    nand_start_of_rw_area: u16 = 0
    padding = Padding(0x28)
    nintendo_logo: Annotated[tuple[u8, ...], 0x9C] = (0,) * 0x9C
    nintendo_logo_checksum: u16 = LOGO_CHECKSUM
    header_checksum: u16 = 0
    debug_rom_offset: u32 = 0
    debug_size: u32 = 0
    debug_ram_address: u32 = 0
    padding = Padding(0x14)


LOGO_CHECKSUM_FIELD = offset_of(RomHeader, "nintendo_logo_checksum")
HEADER_CHECKSUM_FIELD = offset_of(RomHeader, "header_checksum")


class _DirectoryEntry(Struct, size=0x08):
    sub_table_offset: u32 = 0
    first_file_id: u16 = 0
    parent_id: u16 = 0


class FileEntry(Struct, size=0x08):
    start_address: u32 = 0
    end_address: u32 = 0


@dataclass(slots=True)
class Rom:
    header: RomHeader
    files: list[memoryview]
    paths: dict[str, int]
    directories: list[str]
    data: memoryview = field(repr=False)
    fat: list[tuple[int, int]] = field(repr=False)
    read_files: tuple[memoryview, ...] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.read_files = tuple(self.files)

    def file(self, path: str) -> memoryview:
        return self.files[self.file_id(path)]

    def file_id(self, file: str | int) -> int:
        file_id = self.paths.get(file) if isinstance(file, str) else file
        if file_id is None or file_id not in range(len(self.files)):
            raise NotFoundError(f"rom file not found: {file!r}")

        return file_id

    def changed_files(self) -> list[int]:
        pairs = zip(self.files, self.read_files, strict=True)
        return [file_id for file_id, (file, read) in enumerate(pairs) if file is not read and file != read]

    @property
    def sound_archives(self) -> list[str]:
        size = len(SOUND_ARCHIVE_SIGNATURE)
        return [
            path for path, file_id in self.paths.items() if bytes(self.files[file_id][:size]) == SOUND_ARCHIVE_SIGNATURE
        ]

    @property
    def is_signed(self) -> bool:
        if self.header.unit_code & DSI_UNIT_FLAG:
            return True

        flags = self.data[DSI_FLAGS_OFFSET] if len(self.data) > DSI_FLAGS_OFFSET else 0
        return bool(flags & HEADER_RSA_FLAG)


def _crc16_table() -> tuple[int, ...]:
    table = []
    for value in range(BYTE_VALUES):
        crc = value
        for _ in range(BITS_PER_BYTE):
            crc = crc >> 1 ^ CRC16_POLYNOMIAL if crc & 1 else crc >> 1

        table.append(crc)

    return tuple(table)


_CRC16_TABLE = _crc16_table()


def crc16(data: Buffer) -> int:
    crc = CRC16_INITIAL
    for byte in bytes(data):
        crc = crc >> BITS_PER_BYTE ^ _CRC16_TABLE[(crc ^ byte) & BYTE_MASK]

    return crc


def is_nds(data: Buffer) -> bool:
    if len(data) < size_of(RomHeader):
        return False

    reader = BinaryReader(data, ByteOrder.LITTLE)
    logo_checksum: int = reader.unpack_at(LOGO_CHECKSUM_FIELD, "H")[0]
    if logo_checksum != LOGO_CHECKSUM:
        return False

    header_checksum: int = reader.unpack_at(HEADER_CHECKSUM_FIELD, "H")[0]
    return crc16(reader.view_at(0, HEADER_CHECKSUM_FIELD)) == header_checksum


def read(data: Buffer) -> Rom:
    if not is_nds(data):
        raise FormatError(
            "not an NDS ROM: its header's checksums don't match", code="bad-magic", where="the ROM header"
        )

    reader = BinaryReader(data, ByteOrder.LITTLE)
    header = RomHeader.read(reader, 0)
    fat = _read_fat(reader, header)
    files = [reader.view_at(start, end - start) for start, end in fat]
    directories, paths = _read_fnt(reader, header, len(files))
    whole = reader.view_at(0, len(data))
    return Rom(header, files, paths, directories, whole, fat)


def _read_fat(reader: BinaryReader, header: RomHeader) -> list[tuple[int, int]]:
    entry_size = size_of(FileEntry)
    if header.fat_size % entry_size:
        raise FormatError(
            f"the FAT's size isn't a multiple of {entry_size} bytes",
            offset=header.fat_offset,
            code="bad-count",
            where="the FAT",
        )

    fat = []
    for file_id in range(header.fat_size // entry_size):
        offset = header.fat_offset + file_id * entry_size
        entry = FileEntry.read(reader, offset)
        if entry.end_address < entry.start_address:
            raise FormatError(
                f"file {file_id} ends before it starts", offset=offset, code="bad-offset", where="the FAT"
            )

        fat.append((entry.start_address, entry.end_address))

    return fat


def _read_fnt(reader: BinaryReader, header: RomHeader, file_count: int) -> tuple[list[str], dict[str, int]]:
    fnt = header.fnt_offset
    reader = BinaryReader(reader.view_at(0, fnt + header.fnt_size), ByteOrder.LITTLE)
    entries = _read_main_table(reader, fnt)
    table_size = len(entries) * size_of(_DirectoryEntry)
    directories = {0: ""}
    paths: dict[str, int] = {}

    pending = [0]
    while pending:
        index = pending.pop()
        relative = entries[index].sub_table_offset
        sub_table = fnt + relative
        if not table_size <= relative < header.fnt_size:
            raise FormatError(f"fnt directory {index} has an invalid table offset", code="bad-offset", where="the FNT")

        file_id = entries[index].first_file_id
        for name, directory_id in _read_sub_table(reader, sub_table):
            path = _joined(directories[index], name)
            if directory_id is None:
                _add_file(paths, path, file_id, file_count)
                file_id += 1
                continue

            child = directory_id - DIRECTORY_IDS
            if child not in range(len(entries)) or child in directories:
                raise FormatError(
                    f"fnt names directory 0x{directory_id:X} where it can't be",
                    offset=sub_table,
                    code="bad-reference",
                    where="the FNT",
                )

            directories[child] = path
            pending.append(child)

    if len(directories) != len(entries):
        raise FormatError("a directory of the ROM is in no other", offset=fnt, code="bad-reference", where="the FNT")

    by_id = sorted(paths.items(), key=lambda item: item[1])
    return [directories[index] for index in range(len(entries))], dict(by_id)


def _read_main_table(reader: BinaryReader, fnt: int) -> list[_DirectoryEntry]:
    root = _DirectoryEntry.read(reader, fnt)
    count = root.parent_id
    if not 0 < count <= MAX_DIRECTORIES:
        raise FormatError(f"fnt claims {count} directories", offset=fnt, code="bad-count", where="the FNT")

    entry_size = size_of(_DirectoryEntry)
    return [_DirectoryEntry.read(reader, fnt + i * entry_size) for i in range(count)]


def _read_sub_table(reader: BinaryReader, offset: int) -> list[tuple[str, int | None]]:
    names = []
    with reader.at(offset):
        while (kind := reader.u8()) != END_OF_SUB_TABLE:
            if kind == DIRECTORY_FLAG:
                raise FormatError(
                    f"a sub table of FNT has the reserved byte 0x{kind:X}",
                    offset=reader.pos - 1,
                    code="bad-value",
                    where="the FNT",
                )

            name_offset = reader.pos
            raw = reader.bytes(kind & NAME_LENGTH_MASK)
            if not raw.isascii():
                raise UnsupportedError(
                    "nds file names that aren't ASCII aren't supported",
                    offset=name_offset,
                    code="bad-string",
                    where="the FNT",
                )

            directory_id = reader.u16() if kind & DIRECTORY_FLAG else None
            names.append((raw.decode("ascii"), directory_id))

    return names


def _joined(directory: str, name: str) -> str:
    return f"{directory}{SEPARATOR}{name}" if directory else name


def _add_file(paths: dict[str, int], path: str, file_id: int, file_count: int) -> None:
    if file_id >= file_count:
        raise FormatError(
            f"file {path!r} has ID {file_id}, outside the FAT of {file_count} files",
            code="bad-reference",
            where="the FNT",
        )

    if path in paths:
        raise FormatError(f"fnt names two files {path!r}", code="bad-value", where="the FNT")

    paths[path] = file_id
