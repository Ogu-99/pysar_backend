"""Read and lay out Nintendo DS sound archives.

read() links SDAT metadata to embedded file payloads. write() assigns block positions and file allocations.
The optional SYMB table supplies names while INFO supplies playback settings. A tolerant read skips damaged names,
files and layout checks and lists each skip in Sdat.damage.
"""

from dataclasses import dataclass, field

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, Parts, align_up, largest_alignment
from pysar_core.binary.structs import Count, Reserved, Struct, offset_of, size_of, u32
from pysar_core.errors import PysarCoreError, UnsupportedError, WriteError, reading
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


class _Header(Struct, size=0x30):
    # Zero when the archive has no SYMB block.
    symbol_data_offset: u32 = 0
    # Excludes the SYMB block's trailing alignment bytes.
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


@dataclass(frozen=True, slots=True)
class Damage:
    """Something a tolerant read skipped or accepted.

    Attributes:
        kind: "names" (SYMB unreadable), "file" (FAT entry outside the data), "layout" (not laid out like Nintendo's
            tools do), "truncated" (shorter than the header says) or "version" (unknown version).
        file_id: The file a "file" skip lost.
    """

    kind: str
    error: PysarCoreError | None = None
    file_id: int | None = None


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
    damage: list[Damage] = field(default_factory=list)


def read(data: Buffer, *, tolerant: bool = False) -> Sdat:
    """Read an SDAT.

    Args:
        tolerant: Read past damaged names and files and accept other layouts. Each skip goes in Sdat.damage. The
            header, INFO block and FAT must still read.
    """
    if tolerant:
        return _read_tolerant(data)

    reader = BinaryReader(data, ByteOrder.LITTLE)
    file_header = FileHeader.read(reader, MAGIC, VERSIONS)
    header = _read_header(reader, file_header)

    symbols = None
    if header.symbol_data_offset:
        symbols = read_symb(reader, header.symbol_data_offset)

    info = _read_info(reader, header)
    fat = _read_fat(reader, header)
    files: list[bytes | memoryview] = [reader.view_at(file.offset, file.size) for file in fat]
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


def _read_tolerant(data: Buffer) -> Sdat:
    reader = BinaryReader(data, ByteOrder.LITTLE)
    file_header = FileHeader.read(reader, MAGIC, VERSIONS, tolerant=True)
    header = _Header.read(reader, common.HEADER_SIZE)
    damage = []
    if file_header.version not in VERSIONS:
        damage.append(Damage("version"))

    if file_header.file_size > reader.size:
        damage.append(Damage("truncated"))

    symbols = None
    if header.symbol_data_offset:
        try:
            symbols = read_symb(reader, header.symbol_data_offset)
        except PysarCoreError as error:
            damage.append(Damage("names", error))

    info = _read_info(reader, header)
    read_block(reader, header.fat_offset, "FAT ")
    fat = _Fat.read(reader, header.fat_offset + BLOCK_HEADER_SIZE).files
    files: list[bytes | memoryview] = []
    for file_id, file in enumerate(fat):
        try:
            files.append(reader.view_at(file.offset, file.size))
        except PysarCoreError as error:
            damage.append(Damage("file", error, file_id))
            files.append(memoryview(b""))

    version = file_header.version if file_header.version in VERSIONS else VERSIONS.newest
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
        version,
    )
    if not damage:
        # Archives with intact files differ from a strict read only in layout details. Read those as well.
        try:
            _read_header(reader, file_header)
            _read_fat(reader, header)
            sdat.file_alignment, own_sizes = _file_layout(reader, header, fat)
            if own_sizes is not None:
                sdat.padded_sizes = True
                sdat.files = [reader.view_at(file.offset, size) for file, size in zip(fat, own_sizes, strict=True)]

            _check_layout(reader, sdat, file_header.file_size)
        except PysarCoreError as error:
            sdat.file_alignment, sdat.padded_sizes, sdat.files = FILE_ALIGNMENT, False, files
            damage.append(Damage("layout", error))

    sdat.damage = damage
    return sdat


def _read_info(reader: BinaryReader, header: _Header) -> Info:
    read_block(reader, header.info_offset, "INFO")
    info_body = header.info_offset + BLOCK_HEADER_SIZE
    with reading("the INFO block"):
        return Info.read(reader, info_body, base=header.info_offset)


def _read_header(reader: BinaryReader, file_header: FileHeader) -> _Header:
    if file_header.header_size != HEADER_SIZE:
        raise UnsupportedError(
            f"sdat headers of 0x{file_header.header_size:X} bytes aren't supported",
            code="bad-layout",
            where="the file header",
        )

    header = _Header.read(reader, common.HEADER_SIZE)
    named = header.symbol_data_offset != 0
    expected = BLOCK_COUNT if named else UNNAMED_BLOCK_COUNT

    if file_header.block_count != expected:
        kind = "with names" if named else "without names"
        count = file_header.block_count
        raise UnsupportedError(
            f"sdats {kind} that count {count} blocks aren't supported", code="bad-count", where="the file header"
        )

    return header


def _read_fat(reader: BinaryReader, header: _Header) -> list[_FileInfo]:
    read_block(reader, header.fat_offset, "FAT ")
    fat = _Fat.read(reader, header.fat_offset + BLOCK_HEADER_SIZE)

    file_block = read_block(reader, header.file_image_offset, "FILE")
    count = _FileBlock.read(reader, file_block.body).count
    if count != len(fat.files):
        raise UnsupportedError(
            f"sdats whose FILE block counts {count} files and whose FAT lists {len(fat.files)} aren't supported",
            offset=file_block.offset,
            code="bad-count",
        )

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


def _alignments(
    start: int, end: int, fat: list[_FileInfo], own_sizes: list[int] | None = None
) -> tuple[int, int] | None:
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
    position = start
    for file_id, file in enumerate(fat):
        if file.offset < position:
            return UnsupportedError(
                f"sdat file {file_id} starts at 0x{file.offset:X} before the preceding data ends at 0x{position:X}",
                offset=file.offset,
                code="bad-layout",
            )

        position = file.offset + file.size

    if end < position:
        return UnsupportedError(
            f"sdat FILE block ends at 0x{end:X} before its final file ends at 0x{position:X}",
            offset=end,
            code="bad-layout",
        )

    multiples = [end, *(file.offset for file in fat)]
    largest = min(largest_alignment(each) for each in multiples)
    position = start
    for file_id, file in enumerate(fat):
        gap = file.offset - position
        if gap >= largest:
            return UnsupportedError(
                f"sdat file {file_id} has 0x{gap:X} bytes before it, expected fewer than alignment 0x{largest:X}",
                offset=position,
            )

        position = file.offset + file.size

    return UnsupportedError(
        f"sdat final file has 0x{end - position:X} trailing padding bytes, expected fewer than alignment 0x{largest:X}",
        offset=position,
    )


def _check_layout(reader: BinaryReader, sdat: Sdat, file_size: int) -> None:
    head, starts = _layout(sdat)
    stored = reader.view_at(0, min(len(head), reader.size))
    if stored != head:
        offset = _first_difference(stored, head)
        raise UnsupportedError("sdats laid out otherwise than by Nintendo's tools aren't supported", offset=offset)

    ends = [start + len(file) for start, file in zip(starts, sdat.files, strict=True)]
    gaps = zip([len(head), *ends], [*starts, file_size], strict=True)
    for start, end in gaps:
        if any(reader.view_at(start, end - start)):
            raise UnsupportedError("sdats with data between their files aren't supported", offset=start)


def _first_difference(stored: memoryview, written: bytes) -> int:
    for offset, (old, new) in enumerate(zip(stored, written, strict=False)):
        if old != new:
            return offset

    return min(len(stored), len(written))


def write(sdat: Sdat) -> bytes:
    return bytes(write_parts(sdat))


def write_parts(sdat: Sdat) -> Parts:
    alignment = sdat.file_alignment
    if alignment < 1 or alignment & (alignment - 1):
        raise WriteError(f"cannot align the files of an SDAT to 0x{alignment:X} because it isn't a power of two")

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
    file_size = write_file_header(writer, MAGIC, sdat.version, VERSIONS, block_count, HEADER_SIZE)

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
        sdat.streams,
    )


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
