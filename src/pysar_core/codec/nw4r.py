"""Encode and decode Wii wave and stream audio.

Wave helpers support standalone RWAV files and embedded samples. Stream helpers cover beta RSTM layouts and later files
with separate seek histories.
"""

import copy
from array import array
from collections.abc import Iterator, Sequence
from dataclasses import replace
from itertools import islice

from pysar_core.binary import BinaryWriter, Buffer, align_up
from pysar_core.binary.structs import size_of
from pysar_core.codec import dsp_adpcm, pcm
from pysar_core.codec.audio import Audio, SampleArray, check_writable, loop_to_end
from pysar_core.codec.channels import (
    PCM8_SAMPLE_SIZE,
    PCM16_SAMPLE_SIZE,
    ChannelDecoder,
    DspAdpcmDecoder,
    History,
    PcmDecoder,
    stereo_pairs,
)
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats.nw4r.adpcm import AdpcmLoopParam, AdpcmParam, AdpcmParamSet
from pysar_core.formats.nw4r.rstm import ADPC_BLOCK, VERSIONS, BlockHistory, Rstm, StrmDataInfo, TrackInfo, TrackInfoEx
from pysar_core.formats.nw4r.rwav import FORMAT_ADPCM, FORMAT_PCM8, FORMAT_PCM16, Rwav, WaveChannelInfo, WaveInfo
from pysar_core.platform import ByteOrder
from pysar_core.versions import Version

STREAM_BLOCK_SIZE = 0x2000
STREAM_BLOCK_SAMPLES = STREAM_BLOCK_SIZE // dsp_adpcm.FRAME_SIZE * dsp_adpcm.SAMPLES_PER_FRAME
LAST_BLOCK_ALIGNMENT = 0x20

BETA_BLOCK_SIZE = 0x800
BETA_BLOCK_HEADER_SIZE = 0x20
BETA_MAX_CHANNELS = BETA_BLOCK_HEADER_SIZE // size_of(BlockHistory)

PCM_SAMPLE_SIZES = {FORMAT_PCM16: PCM16_SAMPLE_SIZE, FORMAT_PCM8: PCM8_SAMPLE_SIZE}

RAW_WAVE_ALIGNMENT = 0x20


def sample_at_address(sample_format: int, address: int) -> int:
    if sample_format == FORMAT_ADPCM:
        return dsp_adpcm.sample_index(address)

    return address


def address_of_sample(sample_format: int, sample: int) -> int:
    if sample_format == FORMAT_ADPCM:
        return dsp_adpcm.nibble_address(sample)

    return sample


def wave_sample_count(info: WaveInfo) -> int:
    return sample_at_address(info.format, info.loop_end) + 1


def decode_wave(wave: Rwav) -> Audio:
    """Decode the samples that a wave stores.

    Some tools give a wave's end one sample too far. When that sample would
    start a new frame, the wave has no data for it. The game then plays what
    follows the wave. The audio here ends with the stored samples.
    """
    info = wave.info
    sample_count = min(wave_sample_count(info), stored_sample_count(wave))
    sample_data = memoryview(wave.data)

    channels = []
    for channel in info.channels:
        decoder = _decoder(info.format, channel.adpcm_param_set)
        data = sample_data[channel.channel_data_offset :]
        channels.append(decoder.decode(data, sample_count))

    loop = wave_loop(info)
    if loop is not None:
        loop = (loop[0], min(loop[1], sample_count)) if loop[0] < sample_count else None

    return Audio(channels, info.sample_rate, loop)


def wave_loop(info: WaveInfo) -> tuple[int, int] | None:
    if not info.loop_flag:
        return None

    loop_start = sample_at_address(info.format, info.loop_start)
    return loop_to_end(loop_start, wave_sample_count(info))


def stored_sample_count(wave: Rwav) -> int:
    info = wave.info
    if not info.channels:
        return 0

    start = info.channels[0].channel_data_offset
    if len(info.channels) > 1:
        end = info.channels[1].channel_data_offset
    else:
        end = len(wave.data)

    return _sample_count(info.format, end - start)


def encode_wave(audio: Audio, *, sample_format: int = FORMAT_ADPCM, closely: bool = False) -> Rwav:
    check_writable(audio, "wave")
    loop_start = audio.loop[0] if audio.loop is not None else None

    data = bytearray()
    channels = []
    if sample_format == FORMAT_ADPCM:
        encoded = dsp_adpcm.encode_channels(audio.channels, loop_start=loop_start, closely=closely)
        for channel in encoded:
            params = _adpcm_param_set(channel)
            channels.append(WaveChannelInfo(len(data), adpcm_param_set=params))
            data += channel.data
    elif sample_format in PCM_SAMPLE_SIZES:
        for samples in audio.channels:
            channels.append(WaveChannelInfo(len(data)))
            data += _encode_pcm(sample_format, samples)
    else:
        raise UnsupportedError(f"unsupported Wii sample format {sample_format!r}")

    first_sample = loop_start if loop_start is not None else 0
    last_sample = audio.sample_count - 1
    info = WaveInfo(
        format=sample_format,
        loop_flag=audio.loop is not None,
        sample_rate=audio.sample_rate,
        loop_start=address_of_sample(sample_format, first_sample),
        loop_end=address_of_sample(sample_format, last_sample),
        channels=channels,
    )
    return Rwav(info, bytes(data))


def embedded_wave(info: WaveInfo, samples: Buffer) -> Rwav:
    with memoryview(samples).cast("B") as stored:
        start = info.data_location
        end = start + wave_size(info)
        if end > len(stored):
            raise FormatError(f"wave byte range {start}:{end} exceeds {len(stored)} stored bytes")

        return Rwav(copy.deepcopy(info), bytes(stored[start:end]))


def wave_size(info: WaveInfo) -> int:
    size = _channel_size(info)
    ends = [channel.channel_data_offset + size for channel in info.channels]
    return max(ends, default=0)


def pack_waves(waves: Sequence[Rwav]) -> tuple[list[WaveInfo], bytes]:
    infos = []
    parts: list[Buffer] = []
    end = 0
    for wave in waves:
        info = wave.info
        size = _channel_size(info)
        start = end
        channels = []
        data = memoryview(wave.data)
        for channel in info.channels:
            offset = channel.channel_data_offset
            stored = data[offset : offset + size]
            if len(stored) < size:
                raise WriteError(f"wave channel at byte {offset} has {len(stored)} bytes, expected {size}")

            channels.append(replace(channel, channel_data_offset=end - start))
            parts.append(stored)
            end += size

        padding = bytes(-end % RAW_WAVE_ALIGNMENT)
        parts.append(padding)
        end += len(padding)
        infos.append(replace(info, data_location=start, channels=channels))

    return infos, b"".join(parts)


def _channel_size(info: WaveInfo) -> int:
    return _byte_count(info.format, wave_sample_count(info))


def stream_sample_count(stream: Rstm) -> int:
    info = stream.info
    if not info.num_blocks:
        return 0

    full_blocks = info.num_blocks - 1
    return full_blocks * info.block_samples + info.last_block_samples


def decode_stream(stream: Rstm) -> Audio:
    channels = [array("h") for _ in range(stream.channel_count)]
    for block in stream_blocks(stream):
        for channel, samples in zip(channels, block, strict=True):
            channel.extend(samples)

    info = stream.info
    loop = None
    if info.loop_flag:
        loop = loop_to_end(info.loop_start, stream_sample_count(stream))

    return Audio(channels, info.sample_rate, loop)


def stream_blocks(stream: Rstm, first_block: int = 0) -> Iterator[list[SampleArray]]:
    if not 0 <= first_block <= stream.info.num_blocks:
        raise ValueError(f"first_block must be between 0 and {stream.info.num_blocks}, got {first_block!r}")

    if ADPC_BLOCK.available_in(stream.version):
        return _decode_blocks(stream, first_block)

    return islice(_decode_blocks(stream, 0), first_block, None)


def _decode_blocks(stream: Rstm, first_block: int) -> Iterator[list[SampleArray]]:
    info = stream.info
    if first_block == info.num_blocks:
        return

    histories: Sequence[History | None] = [None] * stream.channel_count
    if first_block and info.format == FORMAT_ADPCM:
        histories = _read_histories(stream, first_block)

    decoders = [
        _decoder(info.format, params, history) for params, history in zip(stream.channels, histories, strict=True)
    ]

    sample_data = memoryview(stream.sample_data)
    stride = info.block_size * stream.channel_count + info.block_header_offset
    for block in range(first_block, info.num_blocks):
        start = block * stride + info.block_header_offset
        is_last = block == info.num_blocks - 1
        size = info.last_block_padded_size if is_last else info.block_size
        count = info.last_block_samples if is_last else info.block_samples

        samples = []
        for index, decoder in enumerate(decoders):
            begin = start + index * size
            samples.append(decoder.decode(sample_data[begin : begin + size], count))

        yield samples


def _read_histories(stream: Rstm, block: int) -> list[History]:
    entry_size = stream.info.adpcm_data_size
    if entry_size != size_of(BlockHistory):
        raise UnsupportedError(f"entry size for ADPC is {entry_size!r} bytes, expected {size_of(BlockHistory)}")

    histories = []
    first = block * stream.channel_count
    for channel in range(stream.channel_count):
        offset = (first + channel) * entry_size
        entry = BlockHistory.from_bytes(stream.adpc_data, offset)
        histories.append((entry.yn1, entry.yn2))

    return histories


def encode_stream(
    audio: Audio, version: Version = VERSIONS.newest, *, sample_format: int = FORMAT_ADPCM, closely: bool = False
) -> Rstm:
    """Encode audio as a Wii stream of DSP-ADPCM, PCM16 or PCM8 samples.

    A PCM stream stores no ADPCM parameters and no block histories. closely
    only changes how DSP-ADPCM is encoded.

    Raises:
        UnsupportedError: If a PCM format is asked of an RSTM version before
            1.0. Those versions only store DSP-ADPCM.
    """
    check_writable(audio, "stream")
    if sample_format != FORMAT_ADPCM:
        return _pcm_stream(audio, sample_format, version)

    loop_start = audio.loop[0] if audio.loop is not None else None
    encoded = dsp_adpcm.encode_channels(audio.channels, loop_start=loop_start, closely=closely)
    channels: list[AdpcmParamSet | None] = [_adpcm_param_set(channel) for channel in encoded]
    data = [channel.data for channel in encoded]

    if not ADPC_BLOCK.available_in(version):
        return _beta_stream(audio, data, channels, version)

    info = _stream_info(audio, FORMAT_ADPCM, STREAM_BLOCK_SIZE)
    info.adpcm_data_interval = STREAM_BLOCK_SAMPLES
    info.adpcm_data_size = size_of(BlockHistory)
    return Rstm(
        info=info,
        tracks=stereo_tracks(len(encoded)),
        channels=channels,
        adpc_data=_block_histories(encoded, info.num_blocks),
        sample_data=_interleave(data, info),
        version=version,
    )


def _pcm_stream(audio: Audio, sample_format: int, version: Version) -> Rstm:
    if sample_format not in PCM_SAMPLE_SIZES:
        raise UnsupportedError(f"unsupported Wii sample format {sample_format!r}")

    if not ADPC_BLOCK.available_in(version):
        raise UnsupportedError(f"streams with RSTM version {version} require DSP-ADPCM, got format {sample_format!r}")

    info = _stream_info(audio, sample_format, STREAM_BLOCK_SIZE)
    data = [_encode_pcm(sample_format, samples) for samples in audio.channels]
    channels: list[AdpcmParamSet | None] = [None] * audio.channel_count
    return Rstm(
        info=info,
        tracks=stereo_tracks(audio.channel_count),
        channels=channels,
        adpc_data=b"",
        sample_data=_interleave(data, info),
        version=version,
    )


def _beta_stream(audio: Audio, data: list[bytes], channels: list[AdpcmParamSet | None], version: Version) -> Rstm:
    if len(data) > BETA_MAX_CHANNELS:
        raise UnsupportedError(
            f"streams with RSTM version {version} support at most {BETA_MAX_CHANNELS} channels, got {len(data)}"
        )

    info = _stream_info(audio, FORMAT_ADPCM, BETA_BLOCK_SIZE)
    info.block_header_offset = BETA_BLOCK_HEADER_SIZE
    headers = _beta_block_headers(audio, info.num_blocks)
    sample_data = _interleave(data, info, headers)
    return Rstm(info, [], channels, b"", sample_data, version)


def _stream_info(audio: Audio, sample_format: int, block_size: int) -> StrmDataInfo:
    sample_count = audio.sample_count
    block_samples = _sample_count(sample_format, block_size)
    block_count = (sample_count + block_samples - 1) // block_samples
    last_block_samples = sample_count - (block_count - 1) * block_samples
    last_block_size = _used_size(sample_format, last_block_samples)
    return StrmDataInfo(
        format=sample_format,
        loop_flag=audio.loop is not None,
        sample_rate=audio.sample_rate,
        loop_start=audio.loop[0] if audio.loop is not None else 0,
        loop_end=sample_count,
        num_blocks=block_count,
        block_size=block_size,
        block_samples=block_samples,
        last_block_size=last_block_size,
        last_block_samples=last_block_samples,
        last_block_padded_size=align_up(last_block_size, LAST_BLOCK_ALIGNMENT),
    )


def stereo_tracks(channel_count: int) -> list[TrackInfo | TrackInfoEx]:
    pairs = stereo_pairs(channel_count)
    return [TrackInfoEx(channel_index_table=pair) for pair in pairs]


def _block_histories(channels: list[dsp_adpcm.Encoded], block_count: int) -> bytes:
    decoded = [dsp_adpcm.decode(channel.data, channel.coefficients, channel.sample_count) for channel in channels]

    writer = BinaryWriter(ByteOrder.BIG)
    for block in range(block_count):
        start = block * STREAM_BLOCK_SAMPLES
        for samples in decoded:
            if start:
                BlockHistory(samples[start - 1], samples[start - 2]).write(writer)
            else:
                BlockHistory().write(writer)

    return writer.getvalue()


def _beta_block_headers(audio: Audio, block_count: int) -> list[bytes]:
    # Nintendo's beta tool uses byte offsets into the source PCM for these histories. Preserve its output layout.
    headers = []
    for block in range(block_count):
        writer = BinaryWriter(ByteOrder.BIG)
        position = block * BETA_BLOCK_SIZE
        for samples in audio.channels:
            if position:
                BlockHistory(samples[position - 1], samples[position - 2]).write(writer)
            else:
                BlockHistory().write(writer)

        headers.append(writer.getvalue().ljust(BETA_BLOCK_HEADER_SIZE, b"\0"))

    return headers


def _interleave(channels: list[bytes], info: StrmDataInfo, headers: list[bytes] | None = None) -> bytes:
    parts = []
    for block in range(info.num_blocks):
        if headers is not None:
            parts.append(headers[block])

        start = block * info.block_size
        is_last = block == info.num_blocks - 1
        size = info.last_block_size if is_last else info.block_size
        padded_size = info.last_block_padded_size if is_last else info.block_size
        parts.extend(channel[start : start + size].ljust(padded_size, b"\0") for channel in channels)

    return b"".join(parts)


def _decoder(sample_format: int, params: AdpcmParamSet | None, history: History | None = None) -> ChannelDecoder:
    if sample_format == FORMAT_ADPCM:
        if params is None:
            raise FormatError("channel in DSP-ADPCM audio is missing its predictor parameters")

        param = params.adpcm_param
        start = (param.yn1, param.yn2) if history is None else history
        return DspAdpcmDecoder(param.coef, start)

    sample_size = PCM_SAMPLE_SIZES.get(sample_format)
    if sample_size is None:
        raise UnsupportedError(f"unsupported Wii sample format {sample_format!r}")

    return PcmDecoder(sample_size, ByteOrder.BIG)


def _byte_count(sample_format: int, sample_count: int) -> int:
    if sample_format == FORMAT_ADPCM:
        return dsp_adpcm.byte_count(sample_count)

    return sample_count * _pcm_sample_size(sample_format)


def _used_size(sample_format: int, sample_count: int) -> int:
    if sample_format == FORMAT_ADPCM:
        return dsp_adpcm.used_byte_count(sample_count)

    return sample_count * _pcm_sample_size(sample_format)


def _sample_count(sample_format: int, size: int) -> int:
    if sample_format == FORMAT_ADPCM:
        return size // dsp_adpcm.FRAME_SIZE * dsp_adpcm.SAMPLES_PER_FRAME

    return size // _pcm_sample_size(sample_format)


def _pcm_sample_size(sample_format: int) -> int:
    sample_size = PCM_SAMPLE_SIZES.get(sample_format)
    if sample_size is None:
        raise UnsupportedError(f"unsupported Wii sample format {sample_format!r}")

    return sample_size


def _encode_pcm(sample_format: int, samples: SampleArray) -> bytes:
    if sample_format == FORMAT_PCM16:
        return pcm.encode_pcm16(samples, ByteOrder.BIG)

    return pcm.encode_pcm8(samples)


def _adpcm_param_set(encoded: dsp_adpcm.Encoded) -> AdpcmParamSet:
    start = encoded.initial_state
    loop = encoded.loop_state if encoded.loop_state is not None else start
    return AdpcmParamSet(
        adpcm_param=AdpcmParam(coef=encoded.coefficients, pred_scale=start.predictor_scale),
        adpcm_loop_param=AdpcmLoopParam(loop_pred_scale=loop.predictor_scale, loop_yn1=loop.hist1, loop_yn2=loop.hist2),
    )
