"""Decode FLAC, Ogg Vorbis and MP3 files with the loops their tags store.

decode() reads a whole file into Audio of signed 16-bit samples. format_of() tells the format from the first bytes and
returns None for anything else, like WAV files. EXTENSIONS maps the usual file extensions to the formats.

Loops come from the first match of:

- a RIFF smpl chunk kept in a FLAC APPLICATION block of ID 'riff', as flac --keep-foreign-metadata stores a WAV
  file's chunks,
- LOOPSTART with LOOPLENGTH or LOOPEND in the Vorbis comments of a FLAC or Ogg Vorbis file. Names ignore case.
  LOOPEND is the first sample after the loop. LOOPSTART alone loops to the end.

MP3 files have no standard loop tags. dr_mp3 leaves out the encoder delay and padding a LAME or Xing header gives,
so an MP3 file's samples line up with the audio it was encoded from.
"""

import enum
import struct
from array import array
from dataclasses import dataclass

from pysar_core.binary import Buffer
from pysar_core.codec import _audio_files
from pysar_core.codec.audio import Audio, SampleArray
from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.formats.wav import SamplerInfo, read_sampler

LOOP_START = "LOOPSTART"
LOOP_LENGTH = "LOOPLENGTH"
LOOP_END = "LOOPEND"
# Where the first Ogg page's packet starts, behind its header and a one-entry segment table.
OGG_FIRST_PACKET = 28
VORBIS_ID_HEADER = b"\x01vorbis"


class AudioFormat(enum.Enum):
    FLAC = "FLAC"
    VORBIS = "Ogg Vorbis"
    MP3 = "MP3"


EXTENSIONS = {".flac": AudioFormat.FLAC, ".ogg": AudioFormat.VORBIS, ".mp3": AudioFormat.MP3}


@dataclass(frozen=True, slots=True)
class DecodedFile:
    """A decoded file. sampler is a FLAC file's RIFF smpl chunk, None without one."""

    audio: Audio
    format: AudioFormat
    sampler: SamplerInfo | None = None


def format_of(data: Buffer) -> AudioFormat | None:
    with memoryview(data) as view:
        head = bytes(view[:4])

    if head == b"fLaC":
        return AudioFormat.FLAC

    if head == b"OggS":
        return AudioFormat.VORBIS

    # An ID3v2 tag or an MPEG audio frame. ADTS AAC has the same sync word with layer 0.
    if head[:3] == b"ID3" or (len(head) >= 2 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0 and head[1] & 0x06):
        return AudioFormat.MP3

    return None


def decode(data: Buffer) -> DecodedFile:
    """Decode a FLAC, Ogg Vorbis or MP3 file told apart by content.

    Raises:
        FormatError: If the data is damaged, its loop tags are no sample numbers or lie outside the audio.
        UnsupportedError: If it's none of the three, or an Ogg file of another codec.
    """
    found = format_of(data)
    if found is None:
        with memoryview(data) as view:
            raise UnsupportedError(f"expected a FLAC, Ogg Vorbis or MP3 file, got {bytes(view[:4])!r}")

    try:
        if found is AudioFormat.FLAC:
            return _flac(data)
        if found is AudioFormat.VORBIS:
            return _vorbis(data)
        return _mp3(data)
    except ValueError as err:
        raise FormatError(str(err)) from err


def _flac(data: Buffer) -> DecodedFile:
    pcm, sample_rate, channel_count, comments, riff_chunks = _audio_files.decode_flac(data)
    audio = Audio(_planar(pcm, channel_count), sample_rate)
    sampler = _sampler(riff_chunks)
    if sampler is not None and sampler.loops:
        start, end = sampler.loops[0]
        if not 0 <= start < end <= audio.sample_count:
            raise FormatError(f"FLAC smpl loop {start}..{end} is outside {audio.sample_count} samples")
        audio.loop = start, end
    else:
        audio.loop = _tagged_loop(comments, audio.sample_count, AudioFormat.FLAC)

    return DecodedFile(audio, AudioFormat.FLAC, sampler)


def _vorbis(data: Buffer) -> DecodedFile:
    with memoryview(data) as view:
        if bytes(view[OGG_FIRST_PACKET : OGG_FIRST_PACKET + len(VORBIS_ID_HEADER)]) != VORBIS_ID_HEADER:
            raise UnsupportedError("ogg file has no Vorbis stream. Only Ogg Vorbis is supported")

    pcm, sample_rate, channel_count, comments = _audio_files.decode_vorbis(data)
    audio = Audio(_planar(pcm, channel_count), sample_rate)
    audio.loop = _tagged_loop(comments, audio.sample_count, AudioFormat.VORBIS)
    return DecodedFile(audio, AudioFormat.VORBIS)


def _mp3(data: Buffer) -> DecodedFile:
    pcm, sample_rate, channel_count = _audio_files.decode_mp3(data)
    return DecodedFile(Audio(_planar(pcm, channel_count), sample_rate), AudioFormat.MP3)


def _planar(pcm: bytes, channel_count: int) -> list[SampleArray]:
    samples = array("h")
    samples.frombytes(pcm)
    return [samples[channel::channel_count] for channel in range(channel_count)]


def _sampler(riff_chunks: list[bytes]) -> SamplerInfo | None:
    chunk = next((chunk for chunk in riff_chunks if chunk[:4] == b"smpl"), None)
    if chunk is None:
        return None

    # read_sampler() reads a WAV file, so the chunk goes back into one.
    return read_sampler(b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WAVE" + chunk)


def _tagged_loop(comments: list[bytes], sample_count: int, found: AudioFormat) -> tuple[int, int] | None:
    tags = {}
    for comment in comments:
        name, _, value = comment.decode("utf-8", "replace").partition("=")
        tags[name.upper()] = value

    if LOOP_START not in tags:
        return None

    start = _sample_number(tags, LOOP_START, found)
    if LOOP_LENGTH in tags:
        end = start + _sample_number(tags, LOOP_LENGTH, found)
    elif LOOP_END in tags:
        end = _sample_number(tags, LOOP_END, found)
    else:
        end = sample_count

    if not 0 <= start < end <= sample_count:
        raise FormatError(f"{found.value} loop tags give {start}..{end}, outside {sample_count} samples")

    return start, end


def _sample_number(tags: dict[str, str], name: str, found: AudioFormat) -> int:
    value = tags[name].strip()
    if not (value.isascii() and value.isdigit()):
        raise FormatError(f"{found.value} tag {name} must be a sample number, got {value!r}")

    return int(value)
