from dataclasses import dataclass, field

from pysar_core.binary import (
    BinaryReader,
    BinaryWriter,
    Buffer,
    Parts,
    align_up,
    largest_alignment,
)
from pysar_core.binary.structs import Count, Reserved, Struct, offset_of, size_of, u32
from pysar_core.errors import UnsupportedError, WriteError
from pysar_core.formats.nitro import common
from pysar_core.formats.nitro.common import (
    BLOCK_ALIGNMENT,
    BLOCK_HEADER_SIZE,
    VERSIONS,
    FileHeader,
    read_block,
    write_block,
    write_file_header,
)
from pysar_core.formats.nitro.sdat.info import (
    BankInfo,
    GroupInfo,
    Info,
    PlayerInfo,
    SeqArcInfo,
    SeqInfo,
    StrmInfo,
    StrmPlayerInfo,
    WaveArcInfo,
)
from pysar_core.formats.nitro.sdat.symb import Symbols, read_symb, write_symb
from pysar_core.platform import ByteOrder
from pysar_core.versions import Version

MAGIC = "SDAT"
HEADER_SIZE = 0x40

BLOCK_COUNT = 4
UNNAMED_BLOCK_COUNT = 3

FILE_ALIGNMENT = 0x20
FILE_MAGIC = b"FILE"
FILE_SIZE_FIELD = 0x08


#
# Structs
#


class _Header(Struct, size=0x30):
    # 0 without SYMB.
    symbol_data_offset: u32 = 0
    # The size of SYMB without the padding at its end.
    symbol_data_size: u32 = 0
    info_offset: u32 = 0
    info_size: u32 = 0
    fat_offset: u32 = 0
    fat_size: u32 = 0
    file_image_offset: u32 = 0
    file_image_size: u32 = 0
    padding = Reserved(16)


class _FileInfo(Struct, size=0x10):
    offset: u32 = 0
    size: u32 = 0
    padding = Reserved(4)
    padding = Reserved(4)


class _Fat(Struct):
    count = Count(u32, "files")
    files: list[_FileInfo] = field(default_factory=list)


class _FileBlock(Struct, size=0x08):
    count: u32 = 0
    padding = Reserved(4)


@dataclass(slots=True)
class Sdat:
    sequences: list[SeqInfo | None] = field(default_factory=list)
    sequence_archives: list[SeqArcInfo | None] = field(default_factory=list)
    banks: list[BankInfo | None] = field(default_factory=list)
    wave_archives: list[WaveArcInfo | None] = field(default_factory=list)
    players: list[PlayerInfo | None] = field(default_factory=list)
    groups: list[GroupInfo | None] = field(default_factory=list)
    stream_players: list[StrmPlayerInfo | None] = field(default_factory=list)
    streams: list[StrmInfo | None] = field(default_factory=list)

    files: list[bytes | memoryview] = field(default_factory=list)

    symbols: Symbols | None = field(default_factory=Symbols)
    version: Version = VERSIONS.newest

    file_alignment: int = FILE_ALIGNMENT
    padded_sizes: bool = False


#
# Reading
#


def read(data: Buffer) -> Sdat:
    reader = BinaryReader(data, ByteOrder.LITTLE)
    file_header = FileHeader.read(reader, MAGIC, VERSIONS)
    header = _read_header(reader, file_header)

    symbols = None
    if header.symbol_data_offset:
        symbols = read_symb(reader, header.symbol_data_offset)

    read_block(reader, header.info_offset, "INFO")
    info_body = header.info_offset + BLOCK_HEADER_SIZE
    info = Info.read(reader, info_body, base=header.info_offset)

    fat = _read_fat(reader, header)
    files: list[bytes | memoryview] = [
        reader.view_at(file.offset, file.size) for file in fat
    ]
    alignment, own_sizes = _file_layout(reader, header, fat)
    if own_sizes is not None:
        pairs = zip(fat, own_sizes, strict=True)
        files = [reader.view_at(file.offset, size) for file, size in pairs]

    sdat = Sdat(
        info.seq_offset,
        info.seq_arc_offset,
        info.bank_offset,
        info.wave_arc_offset,
        info.player_info_offset,
        info.group_info_offset,
        info.strm_player_info_offset,
        info.strm_offset,
        files,
        symbols,
        file_header.version,
        alignment,
        padded_sizes=own_sizes is not None,
    )
    _check_layout(reader, sdat, file_header.file_size)
    return sdat


def _read_header(reader: BinaryReader, file_header: FileHeader) -> _Header:
    if file_header.header_size != HEADER_SIZE:
        raise UnsupportedError(f"SDAT headers of 0x{file_header.header_size:X} bytes aren't supported")

    header = _Header.read(reader, common.HEADER_SIZE)
    named = header.symbol_data_offset != 0
    expected = BLOCK_COUNT if named else UNNAMED_BLOCK_COUNT

    if file_header.block_count != expected:
        kind = "with names" if named else "without names"
        count = file_header.block_count
        message = f"SDATs {kind} that count {count} blocks aren't supported"
        raise UnsupportedError(message)

    return header


def _read_fat(reader: BinaryReader, header: _Header) -> list[_FileInfo]:
    read_block(reader, header.fat_offset, "FAT ")
    fat = _Fat.read(reader, header.fat_offset + BLOCK_HEADER_SIZE)

    file_block = read_block(reader, header.file_image_offset, "FILE")
    count = _FileBlock.read(reader, file_block.body).count
    if count != len(fat.files):
        message = f"SDATs whose FILE block counts {count} files and whose FAT"
        message = f"{message} lists {len(fat.files)} aren't supported"
        raise UnsupportedError(message, offset=file_block.offset)

    return fat.files


def _file_layout(reader: BinaryReader, header: _Header, fat: list[_FileInfo]) -> tuple[int, list[int] | None]:
    start = header.file_image_offset + BLOCK_HEADER_SIZE + size_of(_FileBlock)
    end = header.file_image_offset + header.file_image_size
    own_sizes = _own_sizes(reader, fat)

    if own_sizes is not None:
        padded = _alignments(start, end, fat, own_sizes)
        if padded is not None:
            return _nearest(padded), own_sizes

    alignments = _alignments(start, end, fat)
    if alignments is None:
        raise _misaligned(start, end, fat)

    return _nearest(alignments), None


def _own_sizes(reader: BinaryReader, fat: list[_FileInfo]) -> list[int] | None:
    sizes = []
    for file in fat:
        if file.size < common.HEADER_SIZE:
            return None

        own = reader.u32_at(file.offset + FILE_SIZE_FIELD)
        if not common.HEADER_SIZE <= own <= file.size:
            return None

        if any(reader.view_at(file.offset + own, file.size - own)):
            return None

        sizes.append(own)

    if sizes == [file.size for file in fat]:
        return None

    return sizes


def _alignments(start: int, end: int, fat: list[_FileInfo], own_sizes: list[int] | None = None) -> tuple[int, int] | None:
    sizes = own_sizes if own_sizes is not None else [file.size for file in fat]

    multiples = [end]
    gaps = []
    position = start
    for file, size in zip(fat, sizes, strict=True):
        multiples.append(file.offset)
        gaps.append(file.offset - position)
        if own_sizes is not None:
            multiples.append(file.size)
            gaps.append(file.size - size)

        position = file.offset + size

    gaps.append(end - position)
    if min(gaps) < 0:
        return None

    smallest = 1 << max(gaps).bit_length()
    largest = min(largest_alignment(each) for each in multiples)
    return (smallest, largest) if smallest <= largest else None


def _nearest(alignments: tuple[int, int]) -> int:
    smallest, largest = alignments
    return max(smallest, min(largest, FILE_ALIGNMENT))


def _misaligned(start: int, end: int, fat: list[_FileInfo]) -> UnsupportedError:
    unsupported = "aren't supported"
    position = start
    for file_id, file in enumerate(fat):
        if file.offset < position:
            message = "SDATs whose files overlap or aren't in the order of FAT"
            message = f"{message}, like file {file_id},"
            return UnsupportedError(f"{message} {unsupported}", offset=file.offset)

        position = file.offset + file.size

    if end < position:
        message = "SDATs whose FILE block ends before its files do"
        return UnsupportedError(f"{message} {unsupported}", offset=end)

    multiples = [end, *(file.offset for file in fat)]
    largest = min(largest_alignment(each) for each in multiples)
    aligned = f"SDATs whose files are aligned to 0x{largest:X}"
    position = start
    for file_id, file in enumerate(fat):
        gap = file.offset - position
        if gap >= largest:
            message = f"{aligned} but leave 0x{gap:X} bytes before file {file_id}"
            return UnsupportedError(f"{message} {unsupported}", offset=position)

        position = file.offset + file.size

    message = f"{aligned} but leave 0x{end - position:X} bytes after the last one"
    return UnsupportedError(f"{message} {unsupported}", offset=position)


def _check_layout(reader: BinaryReader, sdat: Sdat, file_size: int) -> None:
    head, starts = _layout(sdat)
    stored = reader.view_at(0, min(len(head), reader.size))
    if stored != head:
        offset = _first_difference(stored, head)
        message = "SDATs laid out otherwise than by Nintendo's tools"
        raise UnsupportedError(f"{message} aren't supported", offset=offset)

    ends = [start + len(file) for start, file in zip(starts, sdat.files, strict=True)]
    gaps = zip([len(head), *ends], [*starts, file_size], strict=True)
    for start, end in gaps:
        if any(reader.view_at(start, end - start)):
            message = "SDATs with data between their files aren't supported"
            raise UnsupportedError(message, offset=start)


def _first_difference(stored: memoryview, written: bytes) -> int:
    for offset, (old, new) in enumerate(zip(stored, written, strict=False)):
        if old != new:
            return offset

    return min(len(stored), len(written))


#
# Writing
#


def write(sdat: Sdat) -> bytes:
    return bytes(write_parts(sdat))


def write_parts(sdat: Sdat) -> Parts:
    alignment = sdat.file_alignment
    if alignment < 1 or alignment & (alignment - 1):
        raise WriteError(f"Cannot align the files of an SDAT to 0x{alignment:X} because it isn't a power of two")

    head, starts = _layout(sdat)
    writer = BinaryWriter(ByteOrder.LITTLE)
    writer.write(head)
    for start, file in zip(starts, sdat.files, strict=True):
        writer.zeros(start - writer.pos)
        writer.attach(file)

    writer.align(sdat.file_alignment)
    return writer.parts()


def table_sizes(sdat: Sdat) -> tuple[int, int]:
    writer = BinaryWriter(ByteOrder.LITTLE)
    with write_block(writer, "INFO", BLOCK_ALIGNMENT) as info_block:
        _info_of(sdat).write(writer, base=info_block.offset)

    return info_block.size, _fat_size(len(sdat.files))


def _layout(sdat: Sdat) -> tuple[bytes, list[int]]:
    writer = BinaryWriter(ByteOrder.LITTLE)
    named = sdat.symbols is not None
    block_count = BLOCK_COUNT if named else UNNAMED_BLOCK_COUNT
    file_size = write_file_header(
        writer, MAGIC, sdat.version, VERSIONS, block_count, HEADER_SIZE
    )

    header = _Header()
    header.write(writer)

    if sdat.symbols is not None:
        header.symbol_data_offset = writer.pos
        header.symbol_data_size = write_symb(writer, sdat.symbols)

    with write_block(writer, "INFO", BLOCK_ALIGNMENT) as info_block:
        _info_of(sdat).write(writer, base=info_block.offset)

    header.info_offset, header.info_size = info_block.offset, info_block.size
    header.fat_offset = writer.pos
    starts, end = _write_fat(writer, sdat)
    header.fat_size = writer.pos - header.fat_offset

    header.file_image_offset = writer.pos
    header.file_image_size = end - writer.pos
    writer.write(FILE_MAGIC)
    writer.u32(header.file_image_size)
    _FileBlock(len(sdat.files)).write(writer)

    writer.write_at(common.HEADER_SIZE, header.to_bytes(byte_order=ByteOrder.LITTLE))
    writer.fill(file_size, end)
    return writer.getvalue(), starts


def _info_of(sdat: Sdat) -> Info:
    return Info(
        sdat.sequences,
        sdat.sequence_archives,
        sdat.banks,
        sdat.wave_archives,
        sdat.players,
        sdat.groups,
        sdat.stream_players,
        sdat.streams)


def _write_fat(writer: BinaryWriter, sdat: Sdat) -> tuple[list[int], int]:
    files, alignment = sdat.files, sdat.file_alignment
    fat_size = _fat_size(len(files))
    position = writer.pos + fat_size + BLOCK_HEADER_SIZE + size_of(_FileBlock)
    starts = []

    for file in files:
        position = align_up(position, alignment)
        starts.append(position)
        position += len(file)

    sizes = [len(file) for file in files]
    if sdat.padded_sizes:
        sizes = [align_up(size, alignment) for size in sizes]

    entries = [_FileInfo(start, size) for start, size in zip(starts, sizes, strict=True)]

    with write_block(writer, "FAT ", BLOCK_ALIGNMENT):
        _Fat(entries).write(writer)

    return starts, align_up(position, alignment)


def _fat_size(count: int) -> int:
    return BLOCK_HEADER_SIZE + offset_of(_Fat, "files") + count * size_of(_FileInfo)
