"""Read playable BWAV recordings from Alto resources.

The sound adapter decodes PCM and compressed recordings. Playback needs the full recording when a resource contains only
its prefetch data.
"""

from array import array
from collections.abc import Sequence
from typing import Any

from pysar_core.binary import Buffer
from pysar_core.codec import dsp_adpcm, opus, pcm
from pysar_core.codec.audio import Audio, SampleArray
from pysar_core.codec.resampling import resampled
from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.formats import bwav, nxopus
from pysar_core.formats.support import Target
from pysar_core.platform import ByteOrder, Family, Platform
from pysar_core.sequence.languages import AnySequence
from pysar_core.sounds.banks import Area, Bank, BankFiles, Program, ProgramKind
from pysar_core.sounds.streams import Stream, StreamLayout, StreamTiming, StreamTrack, stereo_pairs
from pysar_core.sounds.wave_sounds import WaveSoundData, WaveSoundEntry
from pysar_core.sounds.waves import DSP_ADPCM, WaveReference, Waves

WAVE_SOUND_ENTRY = WaveSoundEntry
RECORDINGS_ONLY = "playback for Alto supports only BWAV recordings"


def stream_of(stream: bwav.Bwav) -> Stream:
    if stream.prefetch or any(channel.sample_count < channel.original_sample_count for channel in stream.channels):
        raise UnsupportedError(
            "recording contains only a prefetch prefix. Open its BARS beside Resource/Stream or open the full BWAV"
        )

    decoded = [_decode_channel(channel, stream.byte_order) for channel in stream.channels]
    timing = stream_timing(stream)
    audio = Audio(decoded, timing.sample_rate, timing.loop)
    audio.check()
    return Stream(audio, stream_tracks(stream))


def _decode_channel(channel: bwav.Channel, byte_order: ByteOrder) -> SampleArray:
    if channel.codec == bwav.FORMAT_PCM16:
        return pcm.decode_pcm16(channel.samples, byte_order)

    if channel.codec == bwav.FORMAT_ADPCM:
        # The DSP decoder needs complete frames even when the recording ends inside one.
        frame_count = (channel.sample_count + dsp_adpcm.SAMPLES_PER_FRAME - 1) // dsp_adpcm.SAMPLES_PER_FRAME
        frame_bytes = frame_count * dsp_adpcm.FRAME_SIZE
        encoded = channel.samples
        if len(encoded) < frame_bytes:
            encoded = bytes(encoded) + bytes(frame_bytes - len(encoded))

        return dsp_adpcm.decode(encoded, channel.coefficients, channel.sample_count)

    if channel.codec == bwav.FORMAT_OPUS:
        if not channel.sample_count:
            return array("h")
        stream = nxopus.read(channel.samples)
        decoded = opus.decode(stream.packets, nxopus.RATE, pre_skip=stream.pre_skip).channels[0]
        # Some retail streams declare up to a pre-skip more samples than their packets hold. Their loops end at the
        # declared length, so the rest plays as silence.
        missing = channel.sample_count - len(decoded)
        if missing > stream.pre_skip:
            raise FormatError(f"opus channel holds {len(decoded)} samples but declares {channel.sample_count}")
        return decoded[: channel.sample_count] + array("h", bytes(2 * max(0, missing)))

    raise UnsupportedError(f"unsupported BWAV codec {channel.codec!r}")


def encode_opus(audio: Audio, *, bitrate: int = 96000) -> bytes:
    audio.check()
    audio = resampled(audio, nxopus.RATE)
    channels = []
    for index, samples in enumerate(audio.channels):
        mono = Audio([samples], audio.sample_rate, audio.loop)
        pan = index if audio.channel_count == 2 else 2
        channels.append(
            bwav.Channel(
                bwav.FORMAT_OPUS,
                pan,
                audio.sample_rate,
                audio.sample_count,
                audio.sample_count,
                (0,) * 16,
                nxopus.encode(mono, bitrate=bitrate),
                audio.loop,
            )
        )
    return bwav.write(bwav.Bwav(channels))


def stream_tracks(stream: bwav.Bwav) -> list[StreamTrack]:
    return stereo_pairs(len(stream.channels))


def stream_timing(stream: bwav.Bwav) -> StreamTiming:
    channel = stream.channels[0]
    count = channel.original_sample_count
    return StreamTiming(channel.sample_rate, count, channel.loop)


def stream_layout(data: Buffer) -> StreamLayout:
    stream = bwav.read(data)
    return StreamLayout(Family.ALTO, Platform.SWITCH, len(stream.channels), stream_tracks(stream))


def keep_channels(stream: bwav.Bwav, channels: Sequence[int]) -> bwav.Bwav:
    raise UnsupportedError(f"cannot select channels {tuple(channels)!r} from BWAV recordings")


def wave_audio(wave: Any) -> Audio:
    raise UnsupportedError(RECORDINGS_ONLY)


def wave_timing(wave: Any) -> StreamTiming:
    raise UnsupportedError(RECORDINGS_ONLY)


def wave_encoding(wave: Any) -> tuple[int, int]:
    raise UnsupportedError(RECORDINGS_ONLY)


def wave_platform(data: Buffer) -> tuple[Family, Platform]:
    raise UnsupportedError(RECORDINGS_ONLY)


def wave_with_loop(data: Buffer, loop: tuple[int, int] | None) -> bytes:
    raise UnsupportedError(RECORDINGS_ONLY)


def wave_references(contents: object) -> Sequence[WaveReference]:
    return ()


def named_wave_archive(reference: WaveReference) -> int | None:
    return None


def bank_instruments(contents: object) -> list[Any] | None:
    return None


def wave_sound_entries(contents: object) -> list[Any] | None:
    return None


def wave_archive_files(contents: object) -> list[bytes | memoryview] | None:
    return None


def program_kind(contents: Any, number: int) -> ProgramKind | None:
    return None


def zone_areas(contents: Any, number: int) -> list[Area]:
    return []


def waves_of(contents: Any, stored: Any) -> Waves:
    raise UnsupportedError(RECORDINGS_ONLY)


def bank_of(bank: Any, waves: Waves) -> Bank:
    raise UnsupportedError(RECORDINGS_ONLY)


def stored_region(
    program: Program | None, bank: Any, contents: Any, kind: ProgramKind | None = None, replaced: Any = None
) -> Any:
    raise UnsupportedError(RECORDINGS_ONLY)


def archive_waves(wave_archive: Any) -> Waves:
    raise UnsupportedError(RECORDINGS_ONLY)


def wave_file(stored: Buffer) -> bytes:
    raise UnsupportedError(RECORDINGS_ONLY)


def empty_wave_archive(target: Target) -> bytes:
    raise UnsupportedError(RECORDINGS_ONLY)


def archived_wave(wave: Buffer) -> bytes:
    raise UnsupportedError(RECORDINGS_ONLY)


def sequence_of(sequence: Any) -> AnySequence:
    raise UnsupportedError(RECORDINGS_ONLY)


def write_sequence(sequence: AnySequence, target: Target) -> bytes:
    raise UnsupportedError(RECORDINGS_ONLY)


def empty_wave_sound_data(target: Target) -> tuple[bytes, bytes | None]:
    raise UnsupportedError(RECORDINGS_ONLY)


def wave_sound_data_of(data: Any, waves: Waves) -> WaveSoundData:
    raise UnsupportedError(RECORDINGS_ONLY)


def write_bank(bank: Bank, target: Target, *, sample_format: int = DSP_ADPCM, closely: bool = False) -> BankFiles:
    raise UnsupportedError(RECORDINGS_ONLY)
