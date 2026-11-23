"""Read and write BWAV recordings and prefetch data.

read_metadata() inspects channel descriptors without decoding samples. checked_metadata() also checks that the samples
fit the data without reading them. read() retains encoded channel payloads for write(). DSP-ADPCM and supported
Nintendo Opus streams keep their stored loop metadata.
"""

import struct
import zlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Annotated, BinaryIO

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, align_up
from pysar_core.binary.structs import Number, Struct, offset_of, s16, s32, size_of, u16, u32
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats import nxopus
from pysar_core.platform import ByteOrder

MAGIC = b"BWAV"
VERSION = 1
FORMAT_PCM16 = 0
FORMAT_ADPCM = 1
FORMAT_OPUS = 2
SAMPLE_ALIGNMENT = 0x40
OPUS_PREFETCH_ALIGNMENT = 0x200
# Retail prefetch copies keep 8 KiB of DSP-ADPCM or PCM16 per channel, or about a second of decoded Opus.
PREFETCH_SIZE = 0x2000
OPUS_PREFETCH_SAMPLES = 49152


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
ORIGINAL_OFFSET = offset_of(ChannelInfo, "original_offset")
_HEADER_LAYOUTS = {order: struct.Struct(order.value + "4sHHIHH") for order in ByteOrder}
_CHANNEL_LAYOUTS = {order: struct.Struct(order.value + "HHIII16hIIIiIHhhH") for order in ByteOrder}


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
        raise FormatError("not a BWAV recording", code="bad-magic", where="the file header")

    reader.byte_order = reader.byte_order_at(4)
    reader.check(0, HEADER_SIZE)
    header = _Header(*_HEADER_LAYOUTS[reader.byte_order].unpack_from(reader.data, 0))

    if header.version != VERSION:
        raise UnsupportedError(
            f"bwav version {header.version} isn't supported", code="unknown-version", where="the file header"
        )

    if header.prefetch not in (0, 1):
        raise FormatError(
            f"bwav prefetch flag must be 0 or 1, got {header.prefetch}", code="bad-value", where="the file header"
        )
    if not header.channel_count:
        raise FormatError("bwav channel count is 0, expected at least 1", code="bad-count", where="the file header")

    return header


def _read_metadata(reader: BinaryReader, header: _Header) -> Metadata:
    reader.check(HEADER_SIZE, header.channel_count * CHANNEL_SIZE)
    # Collections read tens of thousands of descriptors on open. A plain struct is much faster than ChannelInfo.read().
    layout = _CHANNEL_LAYOUTS[reader.byte_order]
    channels = []
    for index in range(header.channel_count):
        v = layout.unpack_from(reader.data, HEADER_SIZE + index * CHANNEL_SIZE)
        channels.append(
            ChannelInfo(
                v[0], v[1], v[2], v[3], v[4], v[5:21], v[21], v[22], v[23], v[24], v[25], v[26], v[27], v[28], v[29]
            )
        )

    _check_channels(channels)
    for index, channel in enumerate(channels):
        if channel.offset < HEADER_SIZE + len(channels) * CHANNEL_SIZE:
            raise FormatError(
                "bwav samples overlap its channel descriptors",
                offset=HEADER_SIZE + index * CHANNEL_SIZE,
                code="bad-layout",
            )

    return Metadata(reader.byte_order, header.version, header.checksum, bool(header.prefetch), tuple(channels))


def _check_channels(channels: Sequence[Channel | ChannelInfo]) -> None:
    for index, channel in enumerate(channels):
        offset = HEADER_SIZE + index * CHANNEL_SIZE

        if channel.sample_rate <= 0:
            raise FormatError(
                f"bwav channel {index} sample rate must be positive, got {channel.sample_rate}",
                offset=offset,
                code="bad-value",
            )
        if not 0 <= channel.sample_count <= channel.original_sample_count:
            raise FormatError(
                f"bwav channel {index} sample count {channel.sample_count} exceeds 0..{channel.original_sample_count}",
                offset=offset,
                code="bad-count",
            )

        if channel.codec not in (FORMAT_PCM16, FORMAT_ADPCM, FORMAT_OPUS):
            raise UnsupportedError(f"bwav sample codec {channel.codec} isn't supported")

        if channel.loop is not None and (not 0 <= channel.loop[0] < channel.loop[1] <= channel.original_sample_count):
            raise FormatError(
                f"bwav channel {index} loop {channel.loop!r} is outside {channel.original_sample_count} samples",
                offset=offset + 0x3C,
                code="bad-value",
            )

    first = channels[0]
    timing = (first.sample_rate, first.sample_count, first.original_sample_count, first.loop)

    if any(
        (channel.sample_rate, channel.sample_count, channel.original_sample_count, channel.loop) != timing
        for channel in channels[1:]
    ):
        raise FormatError("bwav channels have different rates, lengths or loops", code="bad-value")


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


def checked_metadata(data: Buffer) -> Metadata:
    """Read a recording's header and channel descriptors with the checks read() makes, except those of Opus packets.

    The samples are neither read nor copied, so this stays fast for long recordings.
    """
    reader = BinaryReader(data)
    metadata = _read_metadata(reader, _read_header(reader))
    for index, channel in enumerate(metadata.channels):
        if channel.sample_count:
            limit = min(_channel_end(metadata, index, reader.size), reader.size)
            _stored_size(reader, channel, limit, metadata.prefetch, packets=False)
    return metadata


def _channel_end(metadata: Metadata, index: int, size: int) -> int:
    return metadata.channels[index + 1].offset if index + 1 < len(metadata.channels) else size


def _read_channels(reader: BinaryReader, metadata: Metadata) -> list[Channel]:
    channels = []
    for index, info in enumerate(metadata.channels):
        limit = _channel_end(metadata, index, reader.size)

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
    minimum, prefetch_skip = _stored_size(reader, channel, limit, prefetch, packets=True)
    # The final DSP frame can contain unused nibbles written by the encoder.
    padded = align_up(minimum, 8) if channel.codec == FORMAT_ADPCM else minimum

    return reader.view_at(offset, min(padded, limit - offset)), prefetch_skip


def _stored_size(
    reader: BinaryReader, channel: ChannelInfo, limit: int, prefetch: bool, *, packets: bool
) -> tuple[int, int | None]:
    """Get the bytes a channel's samples take and its Opus prefetch skip.

    Args:
        packets: Check each Opus packet too. Otherwise only the Opus chunk headers are read.

    Raises:
        FormatError: If the samples don't fit before limit.
    """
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
                    f"bwav Opus prefetch skip {prefetch_skip} is not aligned to 16-bit samples",
                    offset=offset,
                    code="bad-value",
                )
            if pcm_end != offset + pcm_size:
                raise FormatError(
                    f"bwav Opus prefetch ends at {pcm_end}, expected {offset + pcm_size}",
                    offset=offset,
                    code="bad-layout",
                )

            minimum = prefetch_skip + pcm_size
        else:
            view = reader.view_at(offset, limit - offset)
            stream = nxopus.read(view) if packets else nxopus.read_header(view)
            _check_opus_channel(stream, channel.sample_rate)
            minimum = stream.byte_length
    else:
        minimum = sample_size(channel.codec, channel.sample_count)

    if limit < offset + minimum:
        raise FormatError("bwav channel samples are truncated", offset=offset, code="truncated")
    return minimum, prefetch_skip


def _check_opus_channel(stream: nxopus.NxOpus | nxopus.Header, sample_rate: int) -> None:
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

    # A partial recording keeps the checksum of the full recording it starts.
    if wave.prefetch or _is_partial(wave.channels) or _samples_unchanged(wave, original_metadata):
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


def prefetch_of(full: Bwav, like: Bwav) -> Bwav:
    """Build the prefetch copy that a BARS resource stores for a streamed recording.

    The copy holds the first samples of each channel and the full recording's offsets and checksum. like is the copy
    being replaced. It sets how many samples are kept and the prefetch flag. A new codec keeps as many bytes of
    DSP-ADPCM or PCM16 samples. Opus copies hold decoded PCM16, with the stream's pre-skip first.

    Raises:
        WriteError: If the channel counts differ or full is itself partial.
    """
    if len(full.channels) != len(like.channels):
        raise WriteError(f"prefetch copy has {len(like.channels)} channels but the recording has {len(full.channels)}")
    if full.prefetch or _is_partial(full.channels):
        raise WriteError("cannot build a prefetch copy from a partial recording")

    kept = _kept(like.channels[0], full.channels[0].codec)
    channels = []
    for channel in full.channels:
        count = min(kept, channel.sample_count)
        skip = None
        if channel.codec == FORMAT_OPUS and count:
            stream = nxopus.read(channel.samples)
            skip = 2 * stream.pre_skip
            samples: bytes | memoryview = _opus_prefix(stream, skip + sample_size(FORMAT_PCM16, count), full.byte_order)
        else:
            samples = channel.samples[: sample_size(channel.codec, count)]

        channels.append(
            Channel(
                channel.codec,
                channel.pan,
                channel.sample_rate,
                channel.original_sample_count,
                count,
                channel.coefficients,
                samples,
                channel.loop,
                channel.predictor,
                channel.history1,
                channel.history2,
                channel.offset,
                0,
                channel.loop_count,
                channel.reserved,
                skip,
            )
        )

    return Bwav(channels, full.byte_order, full.version, like.prefetch, full.checksum)


def _kept(like: Channel, codec: int) -> int:
    if codec == like.codec or not like.sample_count:
        return like.sample_count
    if codec == FORMAT_OPUS:
        return OPUS_PREFETCH_SAMPLES
    size = PREFETCH_SIZE if like.codec == FORMAT_OPUS else sample_size(like.codec, like.sample_count)
    return size // 2 if codec == FORMAT_PCM16 else size // 8 * 14


def write_prefetch(wave: Bwav) -> bytes:
    """Write a prefetch copy that keeps each channel's original_offset into the full recording."""
    data = bytearray(write(wave))
    for index, channel in enumerate(wave.channels):
        at = HEADER_SIZE + index * CHANNEL_SIZE + ORIGINAL_OFFSET
        struct.pack_into(wave.byte_order.value + "I", data, at, channel.original_offset)
    return bytes(data)


def _opus_prefix(stream: nxopus.NxOpus, size: int, byte_order: ByteOrder) -> bytes:
    from pysar_core.codec import opus

    # Retail copies decode the pre-skip samples too and fill the channel up to a 0x200-byte boundary.
    count = align_up(size, OPUS_PREFETCH_ALIGNMENT) // 2
    try:
        decoded = opus.decode(stream.packets, nxopus.RATE, sample_count=count).channels[0]
    except ValueError:
        decoded = opus.decode(stream.packets, nxopus.RATE).channels[0][:count]
    return struct.pack(f"{byte_order.value}{len(decoded)}h", *decoded) + bytes(2 * (count - len(decoded)))


def _is_partial(channels: Sequence[Channel | ChannelInfo]) -> bool:
    return any(channel.sample_count < channel.original_sample_count for channel in channels)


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
