"""Read and write BWAV recordings and prefetch data.

read_metadata() inspects channel descriptors without decoding samples. read() retains encoded channel payloads for
write(). DSP-ADPCM and supported Nintendo Opus streams keep their stored loop metadata.
"""

import struct
import zlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Annotated, BinaryIO

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, align_up
from pysar_core.binary.structs import Number, Struct, s16, s32, size_of, u16, u32
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats import nxopus
from pysar_core.platform import ByteOrder

MAGIC = b"BWAV"
VERSION = 1
FORMAT_PCM16 = 0
FORMAT_ADPCM = 1
FORMAT_OPUS = 2
SAMPLE_ALIGNMENT = 0x40


class _Header(Struct):
    magic: Annotated[bytes, Number("4s")] = MAGIC
    byte_order_mark: u16 = 0xFEFF
    version: u16 = VERSION
    checksum: u32 = 0
    prefetch: u16 = 0
    channel_count: u16 = 0


class ChannelInfo(Struct):
    codec: u16 = FORMAT_PCM16
    pan: u16 = 0
    sample_rate: u32 = 0
    original_sample_count: u32 = 0
    sample_count: u32 = 0
    coefficients: Annotated[tuple[s16, ...], 16] = (0,) * 16
    original_offset: u32 = 0
    offset: u32 = 0
    loop_count: u32 = 1
    loop_end: s32 = -1
    loop_start: u32 = 0
    predictor: u16 = 0
    history1: s16 = 0
    history2: s16 = 0
    reserved: u16 = 0

    @property
    def loop(self) -> tuple[int, int] | None:
        return None if self.loop_end == -1 else (self.loop_start, self.loop_end)


HEADER_SIZE = size_of(_Header)
CHANNEL_SIZE = size_of(ChannelInfo)


@dataclass(frozen=True, slots=True)
class Metadata:
    byte_order: ByteOrder
    version: int
    checksum: int
    prefetch: bool
    channels: tuple[ChannelInfo, ...]


@dataclass(slots=True)
class Channel:
    codec: int
    pan: int
    sample_rate: int
    original_sample_count: int
    sample_count: int
    coefficients: tuple[int, ...]
    samples: bytes | memoryview
    loop: tuple[int, int] | None = None

    predictor: int = 0
    history1: int = 0
    history2: int = 0
    original_offset: int = 0
    offset: int = 0
    loop_count: int = 1
    reserved: int = 0

    prefetch_skip: int | None = None


@dataclass(slots=True)
class Bwav:
    channels: list[Channel] = field(default_factory=list)
    byte_order: ByteOrder = ByteOrder.LITTLE
    version: int = VERSION
    prefetch: bool = False
    checksum: int = 0

    original: bytes | memoryview | None = field(default=None, repr=False)


def sample_size(codec: int, sample_count: int) -> int:
    if sample_count < 0:
        raise ValueError(f"bwav sample count must be nonnegative, got {sample_count}")
    if codec == FORMAT_PCM16:
        return sample_count * 2
    if codec == FORMAT_ADPCM:
        frames, tail = divmod(sample_count, 14)
        return frames * 8 + (1 + (tail + 1) // 2 if tail else 0)
    raise UnsupportedError(f"bwav sample codec {codec} needs a packet reader")


def read_metadata(source: BinaryIO) -> Metadata:
    header_data = source.read(HEADER_SIZE)
    reader = BinaryReader(header_data)
    header = _read_header(reader)
    descriptors = source.read(header.channel_count * CHANNEL_SIZE)
    reader = BinaryReader(header_data + descriptors, reader.byte_order)
    return _read_metadata(reader, header)


def _read_header(reader: BinaryReader) -> _Header:
    if reader.bytes_at(0, 4) != MAGIC:
        raise FormatError("not a BWAV recording")

    reader.byte_order = reader.byte_order_at(4)
    header = _Header.read(reader, 0)

    if header.version != VERSION:
        raise UnsupportedError(f"bwav version {header.version} isn't supported")

    if header.prefetch not in (0, 1):
        raise FormatError(f"bwav prefetch flag must be 0 or 1, got {header.prefetch}")
    if not header.channel_count:
        raise FormatError("bwav channel count is 0, expected at least 1")

    return header


def _read_metadata(reader: BinaryReader, header: _Header) -> Metadata:
    reader.check(HEADER_SIZE, header.channel_count * CHANNEL_SIZE)
    channels = tuple(
        ChannelInfo.read(reader, HEADER_SIZE + index * CHANNEL_SIZE) for index in range(header.channel_count)
    )

    _check_channels(channels)
    for index, channel in enumerate(channels):
        if channel.offset < HEADER_SIZE + len(channels) * CHANNEL_SIZE:
            raise FormatError("bwav samples overlap its channel descriptors", offset=HEADER_SIZE + index * CHANNEL_SIZE)

    return Metadata(reader.byte_order, header.version, header.checksum, bool(header.prefetch), channels)


def _check_channels(channels: Sequence[Channel | ChannelInfo]) -> None:
    for index, channel in enumerate(channels):
        offset = HEADER_SIZE + index * CHANNEL_SIZE

        if channel.sample_rate <= 0:
            raise FormatError(
                f"bwav channel {index} sample rate must be positive, got {channel.sample_rate}", offset=offset
            )
        if not 0 <= channel.sample_count <= channel.original_sample_count:
            raise FormatError(
                f"bwav channel {index} sample count {channel.sample_count} exceeds 0..{channel.original_sample_count}",
                offset=offset,
            )

        if channel.codec not in (FORMAT_PCM16, FORMAT_ADPCM, FORMAT_OPUS):
            raise UnsupportedError(f"bwav sample codec {channel.codec} isn't supported")

        if channel.loop is not None and (not 0 <= channel.loop[0] < channel.loop[1] <= channel.original_sample_count):
            raise FormatError(
                f"bwav channel {index} loop {channel.loop!r} is outside {channel.original_sample_count} samples",
                offset=offset + 0x3C,
            )

    first = channels[0]
    timing = (first.sample_rate, first.sample_count, first.original_sample_count, first.loop)

    if any(
        (channel.sample_rate, channel.sample_count, channel.original_sample_count, channel.loop) != timing
        for channel in channels[1:]
    ):
        raise FormatError("bwav channels have different rates, lengths or loops")


def read(data: Buffer) -> Bwav:
    reader = BinaryReader(data)
    metadata = _read_metadata(reader, _read_header(reader))
    original = memoryview(data)
    return Bwav(
        _read_channels(reader, metadata),
        metadata.byte_order,
        metadata.version,
        metadata.prefetch,
        metadata.checksum,
        original if isinstance(original.obj, bytes) else bytes(original),
    )


def _read_channels(reader: BinaryReader, metadata: Metadata) -> list[Channel]:
    channels = []
    for index, info in enumerate(metadata.channels):
        limit = metadata.channels[index + 1].offset if index + 1 < len(metadata.channels) else reader.size

        samples, prefetch_skip = _read_samples(reader, info, limit, metadata.prefetch)
        channels.append(
            Channel(
                info.codec,
                info.pan,
                info.sample_rate,
                info.original_sample_count,
                info.sample_count,
                info.coefficients,
                samples,
                info.loop,
                info.predictor,
                info.history1,
                info.history2,
                info.original_offset,
                info.offset,
                info.loop_count,
                info.reserved,
                prefetch_skip,
            )
        )

    if not metadata.prefetch:
        _trim_dsp_padding(channels, metadata.checksum)
    return channels


def _read_samples(
    reader: BinaryReader, channel: ChannelInfo, limit: int, prefetch: bool
) -> tuple[memoryview, int | None]:
    if not channel.sample_count:
        return memoryview(b""), None

    limit = min(limit, reader.size)
    offset = channel.offset
    prefetch_skip = None

    if channel.codec == FORMAT_OPUS:
        is_packet_stream = bytes(reader.data[offset : offset + 4]) == struct.pack("<I", nxopus.BASIC)

        if prefetch and not is_packet_stream:
            prefetch_skip, pcm_end = struct.unpack(
                reader.byte_order.value + "II", struct.pack(reader.byte_order.value + "4h", *channel.coefficients[:4])
            )

            pcm_size = sample_size(FORMAT_PCM16, channel.sample_count)
            if prefetch_skip % 2:
                raise FormatError(
                    f"bwav Opus prefetch skip {prefetch_skip} is not aligned to 16-bit samples", offset=offset
                )
            if pcm_end != offset + pcm_size:
                raise FormatError(f"bwav Opus prefetch ends at {pcm_end}, expected {offset + pcm_size}", offset=offset)

            minimum = prefetch_skip + pcm_size
        else:
            stream = nxopus.read(reader.view_at(offset, limit - offset))
            _check_opus_channel(stream, channel.sample_rate)
            minimum = stream.byte_length
    else:
        minimum = sample_size(channel.codec, channel.sample_count)

    if limit < offset + minimum:
        raise FormatError("bwav channel samples are truncated", offset=offset)
    # The final DSP frame can contain unused nibbles written by the encoder.
    padded = align_up(minimum, 8) if channel.codec == FORMAT_ADPCM else minimum

    return reader.view_at(offset, min(padded, limit - offset)), prefetch_skip


def _check_opus_channel(stream: nxopus.NxOpus, sample_rate: int) -> None:
    if stream.channels != 1 or sample_rate != nxopus.RATE:
        raise UnsupportedError("opus BWAV channels need mono 48000 Hz Nintendo streams")


def _trim_dsp_padding(channels: list[Channel], checksum: int) -> None:
    minimum_sizes = [
        sample_size(channel.codec, channel.sample_count) if channel.codec == FORMAT_ADPCM else len(channel.samples)
        for channel in channels
    ]

    if all(len(channel.samples) == size for channel, size in zip(channels, minimum_sizes, strict=True)):
        return
    minimum_crc = 0
    for channel, size in zip(channels, minimum_sizes, strict=True):
        minimum_crc = zlib.crc32(channel.samples[:size], minimum_crc)

    if minimum_crc == checksum:
        for channel, size in zip(channels, minimum_sizes, strict=True):
            channel.samples = channel.samples[:size]


def byte_size(data: Buffer) -> int:
    read(data)
    return len(data)


def write(wave: Bwav) -> bytes:
    if not wave.channels:
        raise WriteError("a BWAV needs at least one channel")

    if wave.version != VERSION:
        raise WriteError(f"bwav version {wave.version} isn't supported")

    if wave.prefetch not in (False, True):
        raise WriteError(f"bwav prefetch flag must be 0 or 1, got {wave.prefetch!r}")

    try:
        _check_channels(wave.channels)
    except (FormatError, UnsupportedError) as error:
        raise WriteError("cannot write BWAV channels with inconsistent metadata") from error

    for channel in wave.channels:
        _check_samples(channel, wave.prefetch)

    original_metadata = None
    if wave.original is not None:
        original_reader = BinaryReader(wave.original)
        original_metadata = _read_metadata(original_reader, _read_header(original_reader))

    preserve = _can_preserve_offsets(wave)
    data = (
        bytearray(wave.original)
        if preserve and wave.original is not None
        else bytearray(HEADER_SIZE + CHANNEL_SIZE * len(wave.channels))
    )

    offsets = []
    for channel in wave.channels:
        offset = channel.offset if preserve else align_up(len(data), SAMPLE_ALIGNMENT)
        if channel.samples:
            if offset > len(data):
                data.extend(bytes(offset - len(data)))
            data[offset : offset + len(channel.samples)] = channel.samples
        offsets.append(offset)

    if wave.prefetch or _samples_unchanged(wave, original_metadata):
        checksum = wave.checksum
    else:
        checksum = 0
        for channel in wave.channels:
            checksum = zlib.crc32(channel.samples, checksum)

    writer = BinaryWriter(wave.byte_order)
    _Header(checksum=checksum, prefetch=int(wave.prefetch), channel_count=len(wave.channels)).write(writer)

    for index, (channel, offset) in enumerate(zip(wave.channels, offsets, strict=True)):
        info = _channel_info(channel, offset, preserve, wave.byte_order)
        if channel.loop is None and original_metadata is not None and index < len(original_metadata.channels):
            info.loop_start = original_metadata.channels[index].loop_start
        info.write(writer)

    data[: writer.pos] = writer.getvalue()

    return bytes(data)


def _samples_unchanged(wave: Bwav, original: Metadata | None) -> bool:
    if original is None or wave.original is None or len(wave.channels) != len(original.channels):
        return False
    stored_channels = _read_channels(BinaryReader(wave.original, original.byte_order), original)
    return all(
        (channel.codec, channel.sample_count, channel.offset) == (stored.codec, stored.sample_count, stored.offset)
        and channel.samples == stored.samples
        for channel, stored in zip(wave.channels, stored_channels, strict=True)
    )


def _can_preserve_offsets(wave: Bwav) -> bool:
    if wave.original is None:
        return False
    end = HEADER_SIZE + CHANNEL_SIZE * len(wave.channels)

    if end > len(wave.original):
        return False

    for channel in wave.channels:
        if channel.offset < end:
            return False
        if channel.samples:
            end = channel.offset + len(channel.samples)
            if end > len(wave.original):
                return False

    return True


def _check_samples(channel: Channel, prefetch: bool) -> None:
    if len(channel.coefficients) != 16:
        raise WriteError(f"bwav channel needs 16 DSP coefficients, got {len(channel.coefficients)}")

    if channel.prefetch_skip is not None:
        if channel.codec != FORMAT_OPUS or not prefetch or channel.prefetch_skip < 0 or channel.prefetch_skip % 2:
            raise WriteError(
                f"bwav skip {channel.prefetch_skip!r} requires Opus prefetch data and an even nonnegative offset"
            )
        minimum = channel.prefetch_skip + sample_size(FORMAT_PCM16, channel.sample_count)
    elif channel.codec == FORMAT_OPUS and channel.samples:
        try:
            stream = nxopus.read(channel.samples)
            _check_opus_channel(stream, channel.sample_rate)
        except (FormatError, UnsupportedError) as error:
            raise WriteError("cannot write BWAV channel with incompatible Opus data") from error
        minimum = stream.byte_length
    elif channel.codec == FORMAT_OPUS:
        if channel.sample_count:
            raise WriteError("opus BWAV samples are missing")
        minimum = 0
    else:
        minimum = sample_size(channel.codec, channel.sample_count)

    if len(channel.samples) < minimum:
        raise WriteError("bwav channel samples are truncated")


def _channel_info(channel: Channel, offset: int, preserve: bool, byte_order: ByteOrder) -> ChannelInfo:
    coefficients = channel.coefficients
    if channel.prefetch_skip is not None:
        writer = BinaryWriter(byte_order)
        writer.u32(channel.prefetch_skip)
        writer.u32(offset + sample_size(FORMAT_PCM16, channel.sample_count))
        coefficients = struct.unpack(byte_order.value + "4h", writer.getvalue()) + coefficients[4:]

    loop_start, loop_end = channel.loop if channel.loop is not None else (0, -1)
    return ChannelInfo(
        channel.codec,
        channel.pan,
        channel.sample_rate,
        channel.original_sample_count,
        channel.sample_count,
        coefficients,
        channel.original_offset if preserve else offset,
        offset,
        channel.loop_count,
        loop_end,
        loop_start,
        channel.predictor,
        channel.history1,
        channel.history2,
        channel.reserved,
    )
