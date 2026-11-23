"""Encode and decode newer NintendoWare audio.

The wave and stream helpers support 3DS and Wii U containers. They apply platform byte order and translate loop state
between file records and Audio.
"""

import zlib
from array import array

from pysar_core.binary import align_up
from pysar_core.codec import dsp_adpcm, pcm
from pysar_core.codec.audio import Audio, SampleArray, check_writable, loop_to_end
from pysar_core.codec.channels import (
    PCM8_SAMPLE_SIZE,
    PCM16_SAMPLE_SIZE,
    ChannelDecoder,
    DspAdpcmDecoder,
    PcmDecoder,
    stereo_pairs,
)
from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.formats.nw import stm, wav
from pysar_core.formats.nw.common import (
    BLOCK_ALIGNMENT,
    BLOCK_HEADER_SIZE,
    DspAdpcmInfo,
    DspAdpcmLoopParam,
    DspAdpcmParam,
    ImaAdpcmInfo,
    family_of,
    of_platform,
)
from pysar_core.formats.nw.stm import Stream, StreamSoundInfo, TrackInfo
from pysar_core.formats.nw.wav import ChannelInfo, Wave, WaveInfo
from pysar_core.platform import ByteOrder, Family, Platform
from pysar_core.versions import Version

LOOP_ALIGNMENTS = {
    Platform.THREE_DS: 64 * wav.DSP_ADPCM_FRAME_SAMPLES,
    Platform.WII_U: wav.DSP_ADPCM_FRAME_SAMPLES,
    Platform.SWITCH: wav.DSP_ADPCM_FRAME_SAMPLES,
}


def _decoder(encoding: int, adpcm: DspAdpcmInfo | ImaAdpcmInfo | None, byte_order: ByteOrder) -> ChannelDecoder:
    if encoding == wav.ENCODING_DSP_ADPCM:
        if not isinstance(adpcm, DspAdpcmInfo):
            raise FormatError("channel in DSP-ADPCM audio is missing its predictor parameters")

        param = adpcm.param
        return DspAdpcmDecoder(param.coef, (param.yn1, param.yn2))

    if encoding == wav.ENCODING_PCM16:
        return PcmDecoder(PCM16_SAMPLE_SIZE, byte_order)

    if encoding == wav.ENCODING_PCM8:
        return PcmDecoder(PCM8_SAMPLE_SIZE, byte_order)

    if encoding == wav.ENCODING_IMA_ADPCM:
        raise UnsupportedError("decoding IMA-ADPCM is not supported for NintendoWare audio")

    raise UnsupportedError(f"unsupported NintendoWare sample encoding {encoding!r}")


def decode_wave(wave: Wave) -> Audio:
    info = wave.info
    byte_order = wave.platform.byte_order
    channels = []
    for channel, samples in zip(info.channels, wave.samples, strict=True):
        decoder = _decoder(info.encoding, channel.adpcm, byte_order)
        channels.append(decoder.decode(memoryview(samples), info.loop_end))

    return Audio(channels, info.sample_rate, wave_loop(info))


def wave_loop(info: WaveInfo) -> tuple[int, int] | None:
    return loop_to_end(info.loop_start, info.loop_end) if info.looped else None


def decode_stream(stream: Stream) -> Audio:
    info = stream.info
    byte_order = stream.platform.byte_order
    decoders = [_decoder(info.encode_method, adpcm, byte_order) for adpcm in stream.channels]
    channels = [array("h") for _ in decoders]
    data = memoryview(stream.sample_data)
    for block in range(info.block_count):
        last = block == info.block_count - 1
        size = info.last_block_padded_bytes if last else info.one_block_bytes
        count = info.one_block_samples
        if last:
            count = info.frame_count - block * info.one_block_samples

        start = block * info.one_block_bytes * len(decoders)
        for index, decoder in enumerate(decoders):
            offset = start + index * size
            stored = data[offset : offset + size]
            held = wav.samples_in(info.encode_method, len(stored))
            channels[index] += decoder.decode(stored, min(count, held))

    for channel in channels:
        missing = info.frame_count - len(channel)
        if missing > 0:
            channel.frombytes(bytes(missing * channel.itemsize))

    loop = loop_to_end(info.loop_start, info.frame_count) if info.is_loop else None
    return Audio(channels, info.sample_rate, loop)


def encode_wave(
    audio: Audio,
    *,
    encoding: int = wav.ENCODING_DSP_ADPCM,
    platform: Platform = Platform.THREE_DS,
    version: Version = wav.VERSIONS[Family.CTR].newest,
    closely: bool = False,
) -> Wave:
    check_writable(audio, "wave")
    version = version.of(family_of(platform))
    info = WaveInfo(encoding, sample_rate=audio.sample_rate)
    stored = _loop_wave(info, audio, platform, version)
    loop_start = info.loop_start if info.looped else None
    byte_order = platform.byte_order
    adpcm, samples = _encoded(stored, encoding, byte_order, loop_start, kind="wave", closely=closely)
    info.channels = [ChannelInfo(adpcm=each) for each in adpcm]
    return Wave(info, samples, platform, version)


def _loop_wave(info: WaveInfo, audio: Audio, platform: Platform, version: Version) -> list[SampleArray]:
    if audio.loop is None:
        info.loop_end = audio.sample_count
        return list(audio.channels)

    start, end = audio.loop
    moved = -start % of_platform(LOOP_ALIGNMENTS, platform)
    info.looped = True
    info.loop_start = start + moved
    info.loop_end = end + moved
    if wav.ORIGINAL_LOOP_START.available_in(version):
        info.original_loop_start = start

    after = moved + of_platform(wav.LOOP_TAIL_SAMPLES, platform)
    return [samples + _loop_part(samples, audio.loop, after) for samples in audio.channels]


def _encoded(
    channels: list[SampleArray],
    encoding: int,
    byte_order: ByteOrder,
    loop_start: int | None,
    *,
    kind: str,
    closely: bool,
) -> tuple[list[DspAdpcmInfo | None], list[bytes | memoryview]]:
    if encoding == wav.ENCODING_DSP_ADPCM:
        encoded = dsp_adpcm.encode_channels(channels, loop_start=loop_start, closely=closely)
        infos: list[DspAdpcmInfo | None] = [_dsp_adpcm_info(each) for each in encoded]
        return infos, [each.data for each in encoded]

    if encoding == wav.ENCODING_PCM16:
        data: list[bytes | memoryview] = [pcm.encode_pcm16(channel, byte_order) for channel in channels]
        return [None] * len(channels), data

    if encoding == wav.ENCODING_PCM8:
        return [None] * len(channels), [pcm.encode_pcm8(each) for each in channels]

    raise UnsupportedError(f"cannot encode {kind} with NintendoWare encoding {encoding!r}")


def _loop_part(samples: SampleArray, loop: tuple[int, int], count: int) -> SampleArray:
    start, end = loop
    whole = samples[start:end]
    repeats, rest = divmod(count, len(whole))
    return whole * repeats + whole[:rest]


def _dsp_adpcm_info(encoded: dsp_adpcm.Encoded) -> DspAdpcmInfo:
    start = encoded.initial_state
    loop = encoded.loop_state if encoded.loop_state is not None else start
    return DspAdpcmInfo(
        DspAdpcmParam(coef=encoded.coefficients, pred_scale=start.predictor_scale),
        DspAdpcmLoopParam(loop.predictor_scale, loop.hist1, loop.hist2),
    )


def encode_stream(
    audio: Audio,
    *,
    encoding: int = wav.ENCODING_DSP_ADPCM,
    platform: Platform = Platform.THREE_DS,
    version: Version = stm.VERSIONS[Family.CTR].oldest,
    closely: bool = False,
) -> Stream:
    check_writable(audio, "stream")
    version = version.of(family_of(platform))
    most = of_platform(stm.PLAYED_CHANNELS, platform)
    if audio.channel_count > most:
        raise UnsupportedError(f"{platform.value} streams support at most {most} channels, got {audio.channel_count}")

    block_samples = wav.samples_in(encoding, stm.BLOCK_SIZE)
    info = StreamSoundInfo(
        encode_method=encoding,
        sample_rate=audio.sample_rate,
        one_block_bytes=stm.BLOCK_SIZE,
        one_block_samples=block_samples,
        seek_info_interval_samples=block_samples,
    )
    stored = _loop_stream(info, audio, platform, version)
    _count_blocks(info, len(stored[0]))

    loop_start = info.loop_start if info.is_loop else None
    byte_order = platform.byte_order
    channels, data = _encoded(stored, encoding, byte_order, loop_start, kind="stream", closely=closely)
    seek_data = None
    if encoding == wav.ENCODING_DSP_ADPCM:
        seek_data = _seek_data(stored, info, byte_order)

    tracks = None
    if stm.OWN_TRACKS.available_in(version):
        pairs = stereo_pairs(len(stored))
        tracks = [TrackInfo(global_channel_index_table=pair) for pair in pairs]

    sample_data = _blocks(data, info)
    if stm.CHECKSUM.available_in(version):
        # The game only compares it with a prefetch file's. Which bytes Nintendo's tools hash isn't known.
        info.checksum = zlib.crc32(sample_data)

    return Stream(
        info=info,
        tracks=tracks,
        channels=list(channels),
        seek_data=seek_data,
        sample_data=sample_data,
        platform=platform,
        version=version,
    )


def _loop_stream(info: StreamSoundInfo, audio: Audio, platform: Platform, version: Version) -> list[SampleArray]:
    start, end = audio.loop or (0, audio.sample_count)
    if stm.ORIGINAL_LOOP.available_in(version):
        info.original_loop_start, info.original_loop_end = start, end

    info.frame_count = end
    if audio.loop is None:
        return list(audio.channels)

    block_samples = info.one_block_samples
    moved = max(align_up(start, block_samples), block_samples) - start
    info.is_loop = True
    info.loop_start = start + moved
    info.frame_count = end + moved
    after = moved + of_platform(wav.LOOP_TAIL_SAMPLES, platform)
    return [samples + _loop_part(samples, audio.loop, after) for samples in audio.channels]


def _count_blocks(info: StreamSoundInfo, stored_samples: int) -> None:
    block_samples = info.one_block_samples
    info.block_count = -(-info.frame_count // block_samples)
    before_last = (info.block_count - 1) * block_samples
    info.last_block_samples = info.frame_count - before_last
    used = _used_size(info.encode_method, stored_samples - before_last)
    info.last_block_bytes = min(used, stm.BLOCK_SIZE)
    info.last_block_padded_bytes = align_up(info.last_block_bytes, BLOCK_ALIGNMENT)


def _used_size(encoding: int, sample_count: int) -> int:
    if encoding == wav.ENCODING_DSP_ADPCM:
        return dsp_adpcm.used_byte_count(sample_count)

    return wav.stored_size(encoding, sample_count)


def _blocks(channels: list[bytes | memoryview], info: StreamSoundInfo) -> bytes:
    parts: list[bytes] = []
    for block in range(info.block_count):
        last = block == info.block_count - 1
        size = info.last_block_padded_bytes if last else info.one_block_bytes
        start = block * info.one_block_bytes
        parts.extend(bytes(channel[start : start + size]).ljust(size, b"\0") for channel in channels)

    return b"".join(parts)


def _seek_data(channels: list[SampleArray], info: StreamSoundInfo, byte_order: ByteOrder) -> bytes:
    entries = array("h")
    for block in range(info.block_count):
        start = block * info.one_block_samples
        for samples in channels:
            entries.append(samples[start - 1] if start >= 1 else 0)
            entries.append(samples[start - 2] if start >= 2 else 0)

    data = pcm.encode_pcm16(entries, byte_order)
    padded = align_up(BLOCK_HEADER_SIZE + len(data), BLOCK_ALIGNMENT)
    return data.ljust(padded - BLOCK_HEADER_SIZE, b"\0")
