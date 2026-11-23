"""Read and write embedded wave tables from early Wii sound formats.

The bank and wave-sound parsers share these WAVE block layouts. Version 0.1 stores a single channel directly.
Later beta layouts use channel tables and may include an explicit wave count.
"""

from dataclasses import field
from typing import Annotated

from pysar_core.binary import BinaryReader, BinaryWriter
from pysar_core.binary.structs import ImpliedCount, ReadContext, Struct
from pysar_core.errors import FormatError, WriteError
from pysar_core.formats.nw4r.fields import Offset
from pysar_core.formats.nw4r.file_layout import BLOCK_HEADER_SIZE, BlockLocation, write_block
from pysar_core.formats.nw4r.rwav import EmbeddedWaveInfo, WaveInfo
from pysar_core.versions import Feature, Version

BLOCK_MAGICS = ("DATA", "WAVE")
FILE_ALIGNMENT = 0x20

DATA_RESERVED_SIZE = 0x20
MAX_WAVE_INDEX = 0xFFFF

OFFSET_SIZE = 4

# Version 0.1 stores one channel directly in WaveInfo. Later versions use a channel table.
WAVE_CHANNELS = Feature("WaveInfos with a channel table", since=Version(0, 2))


class _WaveCount(ImpliedCount):
    def decode(self, context: ReadContext, values: tuple[()], offset: int) -> int:
        first_wave_offset = context.reader.u32_at(offset)

        # Zero is padding in an empty block. Valid wave offsets are nonzero.
        if first_wave_offset == 0:
            return 0

        table_offset = offset - context.required_base
        table_size = first_wave_offset - table_offset
        if table_size <= 0 or table_size % OFFSET_SIZE:
            raise FormatError(
                f"first wave offset 0x{first_wave_offset:X} cannot hold a nonempty table of {OFFSET_SIZE}-byte offsets",
                offset=offset,
                code="bad-offset",
            )

        return table_size // OFFSET_SIZE


_WaveInfo = Annotated[WaveInfo, EmbeddedWaveInfo(WAVE_CHANNELS)]


class _WaveBlock(Struct):
    count = _WaveCount("waves")
    waves: list[Offset[_WaveInfo]] = field(default_factory=list)


def read_wave_block(reader: BinaryReader, block: BlockLocation, version: Version) -> list[WaveInfo]:
    # Empty WAVE blocks may omit alignment bytes after the header.
    if block.size <= BLOCK_HEADER_SIZE:
        return []

    block_reader = BinaryReader(reader.view_at(0, block.offset + block.size), reader.byte_order)
    body = _WaveBlock.read(block_reader, block.body, base=block.offset, version=version)
    return body.waves


def write_wave_block(writer: BinaryWriter, waves: list[WaveInfo], version: Version) -> BlockLocation:
    with write_block(writer, "WAVE", FILE_ALIGNMENT) as block:
        _WaveBlock(waves).write(writer, base=block.offset, version=version)

    return block


def check_wave_index(wave_index: int, magic: str, version: Version) -> None:
    if not 0 <= wave_index <= MAX_WAVE_INDEX:
        raise WriteError(
            f"cannot store wave index {wave_index} in {magic!r} version {version}, expected 0..{MAX_WAVE_INDEX}"
        )
