"""Read and write Wii wave sample files.

read() loads WaveInfo with encoded channel samples. write() assigns metadata and sample offsets.
Older WaveInfo layouts also appear inside banks and wave-sound files.
"""

from dataclasses import dataclass, field
from typing import Self

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, Slot
from pysar_core.binary.structs import (
    Count,
    Kind,
    Padding,
    Placement,
    ReadContext,
    Struct,
    WriteContext,
    bool8,
    converted,
    offset_of,
    size_of,
    u8,
    u16,
    u32,
)
from pysar_core.errors import UnsupportedError, WriteError
from pysar_core.formats.nw4r.adpcm import AdpcmParamSet
from pysar_core.formats.nw4r.fields import WORD_SIZE, Offset, OptionalOffset, SampleRate
from pysar_core.formats.nw4r.file_layout import (
    BLOCK_HEADER_SIZE,
    FileHeader,
    fill_block_directory,
    read_blocks,
    reserve_block_directory,
    write_block,
    write_file_header,
)
from pysar_core.versions import Feature, Version, VersionRange

MAGIC = "RWAV"
VERSIONS = VersionRange(Version(1, 0), Version(1, 2))

HEADER_SIZE = 0x20
BLOCK_ALIGNMENT = 0x20

BLOCK_MAGICS = ("INFO", "DATA")

FORMAT_PCM8 = 0
FORMAT_PCM16 = 1
FORMAT_ADPCM = 2

MAX_MONO_SAMPLE_RATE = 0xFFFF

DATA_LOCATION_OFFSET = 0
DATA_LOCATION_ADDRESS = 1

FULL_VOLUME = 0x01000000


class WaveChannelInfo(Struct, size=0x1C):
    channel_data_offset: u32 = 0
    # PCM waves have no ADPCM parameters.
    adpcm_param_set: OptionalOffset[AdpcmParamSet] = None
    volume_front_left: u32 = FULL_VOLUME
    volume_front_right: u32 = FULL_VOLUME
    volume_rear_left: u32 = FULL_VOLUME
    volume_rear_right: u32 = FULL_VOLUME
    padding = Padding(4)


class WaveInfo(Struct, size=0x1C):
    format: u8 = FORMAT_ADPCM
    loop_flag: bool8 = False
    num_channels = Count(u8, "channels")
    sample_rate: SampleRate = 32000
    data_location_type: u8 = DATA_LOCATION_OFFSET
    padding = Padding(1)
    loop_start: u32 = 0
    loop_end: u32 = 0
    channels: Offset[list[Offset[WaveChannelInfo]]] = field(default_factory=list)
    data_location: u32 = 0
    padding = Padding(4)


class CompactWaveChannelInfo(Struct, size=0x18):
    channel_data_offset: u32 = 0
    adpcm_param_set: OptionalOffset[AdpcmParamSet] = None
    volume_front_left: u32 = FULL_VOLUME
    volume_front_right: u32 = FULL_VOLUME
    volume_rear_left: u32 = FULL_VOLUME
    volume_rear_right: u32 = FULL_VOLUME


class CompactWaveInfo(Struct, size=0x18):
    format: u8 = FORMAT_ADPCM
    loop_flag: bool8 = False
    num_channels = Count(u8, "channels")
    sample_rate: SampleRate = 32000
    data_location_type: u8 = DATA_LOCATION_OFFSET
    padding = Padding(1)
    loop_start: u32 = 0
    loop_end: u32 = 0
    channels: Offset[list[Offset[CompactWaveChannelInfo]]] = field(default_factory=list)
    data_location: u32 = 0

    @classmethod
    def from_wave_info(cls, info: WaveInfo) -> Self:
        channels = [converted(item, CompactWaveChannelInfo) for item in info.channels]
        return converted(info, cls, channels=channels)

    def to_wave_info(self) -> WaveInfo:
        channels = [converted(item, WaveChannelInfo) for item in self.channels]
        return converted(self, WaveInfo, channels=channels)


class MonoWaveInfo(Struct, size=0x40):
    format: u8 = FORMAT_ADPCM
    loop_flag: bool8 = False
    sample_rate: u16 = 32000
    loop_start: u32 = 0
    loop_end: u32 = 0
    data_location: u32 = 0
    adpcm_param_set: AdpcmParamSet = field(default_factory=AdpcmParamSet)

    @classmethod
    def from_wave_info(cls, info: WaveInfo) -> Self:
        if len(info.channels) != 1:
            count = len(info.channels)
            raise WriteError(f"mono WaveInfos hold a single channel, not {count}")

        (channel,) = info.channels
        params = channel.adpcm_param_set
        if channel != WaveChannelInfo(adpcm_param_set=params):
            raise WriteError("mono WaveInfos store neither a channel offset nor volumes")

        if info.data_location_type != DATA_LOCATION_OFFSET:
            raise WriteError("mono WaveInfos only store offsets as data locations")

        if info.sample_rate > MAX_MONO_SAMPLE_RATE:
            raise WriteError(f"mono WaveInfos store sample rates up to {MAX_MONO_SAMPLE_RATE}, not {info.sample_rate}")

        if params is None:
            if info.format == FORMAT_ADPCM:
                raise WriteError("a mono DSP-ADPCM wave has no ADPCM parameters")

            params = AdpcmParamSet()

        return converted(info, cls, adpcm_param_set=params)

    def to_wave_info(self) -> WaveInfo:
        params: AdpcmParamSet | None = self.adpcm_param_set
        if self.format != FORMAT_ADPCM and params == AdpcmParamSet():
            params = None

        channels = [WaveChannelInfo(adpcm_param_set=params)]
        return converted(self, WaveInfo, channels=channels)


StoredWaveInfo = WaveInfo | CompactWaveInfo | MonoWaveInfo


@dataclass(slots=True)
class Rwav:
    info: WaveInfo
    data: bytes | memoryview
    version: Version = VERSIONS.newest


def read_wave_info(reader: BinaryReader, offset: int) -> WaveInfo:
    return WaveInfo.read(reader, offset, base=offset)


def write_wave_info(writer: BinaryWriter, info: StoredWaveInfo) -> None:
    info.write(writer, base=writer.pos, placement=Placement.BREADTH_FIRST)


class EmbeddedWaveInfo(Kind):
    def __init__(self, channel_tables: Feature, reserved_words: Feature | None = None) -> None:
        self.channel_tables = channel_tables
        self.reserved_words = reserved_words

    @property
    def alignment(self) -> int:
        return WORD_SIZE

    def read(self, context: ReadContext, offset: int) -> tuple[WaveInfo, int]:
        stored_as = self._layout(context.version)
        info = stored_as.read(context.reader, offset, base=offset)
        end = offset + size_of(stored_as)
        if isinstance(info, WaveInfo):
            return info, end

        return info.to_wave_info(), end

    def write(self, context: WriteContext, value: WaveInfo) -> None:
        stored_as = self._layout(context.version)
        info: StoredWaveInfo = value
        if not issubclass(stored_as, WaveInfo):
            info = stored_as.from_wave_info(value)

        write_wave_info(context.writer, info)

    def _layout(self, version: Version | None) -> type[StoredWaveInfo]:
        if version is None:
            raise TypeError("embedded WaveInfos need the version of their file")

        if not self.channel_tables.available_in(version):
            return MonoWaveInfo

        if self.reserved_words is None or not self.reserved_words.available_in(version):
            return CompactWaveInfo

        return WaveInfo


def read(data: Buffer) -> Rwav:
    """Read a wave file. Its samples come from the DATA block.

    The data location in the INFO block should point at that block. Some
    tools store another value there. The game follows the location and plays
    such a wave from the wrong place. data_location_shift() tells how far off
    a file's location is.
    """
    reader = BinaryReader(data)
    header = FileHeader.read(reader, MAGIC, VERSIONS)
    info_block, data_block = read_blocks(reader, header, BLOCK_MAGICS)

    info_reader = BinaryReader(reader.view_at(0, info_block.offset + info_block.size))
    info = read_wave_info(info_reader, info_block.body)
    if info.data_location_type != DATA_LOCATION_OFFSET:
        raise UnsupportedError("rwav files with a runtime address as data location are not supported")

    sample_size = data_block.size - BLOCK_HEADER_SIZE
    sample_data = reader.view_at(data_block.body, sample_size)
    return Rwav(info, sample_data, header.version)


def data_location_shift(data: Buffer) -> int:
    """Return how many bytes a wave file's data location is away from its DATA block.

    0 is what the game's own tools write. With another value the game starts
    to play that many bytes after the first sample, or before it when the
    value is negative.
    """
    _, stored, right = _data_location(data)
    return stored - right


def with_data_located(data: Buffer) -> bytes:
    """Return a wave file whose data location points at its DATA block."""
    place, _, right = _data_location(data)
    located = bytearray(data)
    located[place : place + WORD_SIZE] = right.to_bytes(WORD_SIZE, "big")

    return bytes(located)


def _data_location(data: Buffer) -> tuple[int, int, int]:
    """Return the offset of the data location, its value and the value that points at the DATA block."""
    reader = BinaryReader(data)
    header = FileHeader.read(reader, MAGIC, VERSIONS)
    info_block, data_block = read_blocks(reader, header, BLOCK_MAGICS)
    place = info_block.body + offset_of(WaveInfo, "data_location")

    return place, reader.u32_at(place), data_block.offset - info_block.body


def write(rwav: Rwav) -> bytes:
    if rwav.info.data_location_type != DATA_LOCATION_OFFSET:
        raise UnsupportedError("rwav files with a runtime address as data location are not supported")

    writer = BinaryWriter()
    block_count = len(BLOCK_MAGICS)
    file_size = write_file_header(writer, MAGIC, rwav.version, VERSIONS, HEADER_SIZE, block_count)
    block_directory = reserve_block_directory(writer, block_count)
    writer.align(HEADER_SIZE)

    with write_block(writer, "INFO", BLOCK_ALIGNMENT) as info_block:
        write_wave_info(writer, rwav.info)

    # Patch sample offsets after the DATA block position is known.
    data_location = Slot(info_block.body + offset_of(WaveInfo, "data_location"), "I")
    with write_block(writer, "DATA", BLOCK_ALIGNMENT) as data_block:
        writer.fill(data_location, data_block.offset - info_block.body)
        writer.write(rwav.data)

    fill_block_directory(writer, block_directory, [info_block, data_block])
    writer.fill(file_size, writer.pos)

    return writer.getvalue()
