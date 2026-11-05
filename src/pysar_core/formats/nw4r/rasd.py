"""Read and write Wii animation sound triggers.

read() loads RASD frame ranges and sound events. write() serializes the supported event table.
Flags distinguish one-shot triggers from sounds played throughout a frame range.
"""

from dataclasses import dataclass, field

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer
from pysar_core.binary.structs import Padding, Struct, cstring, f32, s8, s32, u8, u32
from pysar_core.formats.nw4r.fields import OptionalLocalRef, Ref, Table
from pysar_core.formats.nw4r.file_layout import (
    FileHeader,
    fill_block_directory,
    read_blocks,
    reserve_block_directory,
    write_block,
    write_file_header,
)
from pysar_core.versions import Version, VersionRange

MAGIC = "RASD"
VERSIONS = VersionRange(Version(1, 0), Version(1, 0))

HEADER_SIZE = 0x20
BLOCK_ALIGNMENT = 0x20

BLOCK_MAGICS = ("DATA",)

INVALID_ID = 0xFFFFFFFF

# Without this flag playback spans the frame range. With it playback starts once at the first frame.
FRAME_TRIGGER = 0x01

FRAME_END_INFINITE = 0x02
FRAME_START_INFINITE = 0x04


class AnimEvent(Struct, size=0x20):
    option_flag: u32 = 0
    sound_id: u32 = INVALID_ID
    sound_name: OptionalLocalRef[cstring] = None
    volume: u8 = 128
    padding = Padding(3)
    pitch: f32 = 1.0
    padding = Padding(4)
    user_param: u32 = 0


class AnimEventRef(Struct):
    start_frame: s32 = 0
    end_frame: s32 = 0
    frame_flag: u8 = 0
    loop_offset: s8 = 0
    loop_interval: u8 = 0
    padding = Padding(1)
    event: Ref[AnimEvent] = field(default_factory=AnimEvent)


class _DataBlock(Struct):
    frame_size: u32 = 0
    events: Ref[Table[AnimEventRef]] = field(default_factory=list)


@dataclass(slots=True)
class Rasd:
    frame_size: int
    events: list[AnimEventRef] = field(default_factory=list)
    version: Version = VERSIONS.newest


def read(data: Buffer) -> Rasd:
    reader = BinaryReader(data)
    header = FileHeader.read(reader, MAGIC, VERSIONS)
    (data_block,) = read_blocks(reader, header, BLOCK_MAGICS)

    body = data_block.body
    section_reader = BinaryReader(reader.view_at(0, data_block.offset + data_block.size))
    animation = _DataBlock.read(section_reader, body, base=body)
    return Rasd(animation.frame_size, animation.events, header.version)


def write(rasd: Rasd) -> bytes:
    writer = BinaryWriter()
    block_count = len(BLOCK_MAGICS)
    file_size = write_file_header(writer, MAGIC, rasd.version, VERSIONS, HEADER_SIZE, block_count)
    block_directory = reserve_block_directory(writer, block_count)
    writer.align(HEADER_SIZE)

    with write_block(writer, "DATA", BLOCK_ALIGNMENT) as data_block:
        body = _DataBlock(rasd.frame_size, rasd.events)
        body.write(writer, base=data_block.body)

    fill_block_directory(writer, block_directory, [data_block])
    writer.fill(file_size, writer.pos)

    return writer.getvalue()
