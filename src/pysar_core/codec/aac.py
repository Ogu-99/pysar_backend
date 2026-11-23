"""Decode ADTS AAC, the AAC files NintendoWare's stream sounds play.

decode() returns a whole file as Audio. info() tells its sample rate, channels and length from the frame headers and
the first two frames. FAAD2 decodes AAC-LC, and HE-AAC with SBR and PS. HE-AAC plays at twice the rate its headers
give, with twice the samples per frame. Parametric stereo makes a mono core stereo.

ADTS has no field for an encoder's delay, so a file starts with the encoder's delay of near-silence. Callers that know
their encoder pass its delay in samples of the AAC core, and positions count from its end. NintendoWare's on the Wii U
is NINTENDOWARE_ENCODER_DELAY. With no delay positions count every sample the decoder puts out, those of the first frame
included, as vgmstream and the 3DS do. Files may start with an ID3v2 tag and end in zero bytes of padding.

Channels come in WAV order, the order of ffmpeg and of multichannel WAV files. The surround layouts of 3 to 6 channels
put left and right first, then the centre, the LFE and the surrounds. Stereo pairs of them make sense as tracks. Other
layouts keep the order of the file's elements.

decode() spreads a long AAC-LC file over threads in chunks of frames. FAAD2 releases the GIL. Each chunk decodes the
frame before it first and drops its output, so the transform's overlap is the same as in one decode from the start.

A damaged or cut short file raises DamagedAacError, which holds the decoded audio of the intact frames before it.
AdtsFile holds a standalone file's bytes for opening it as a loose stream.
"""

import os
from array import array
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial

from pysar_core.binary import Buffer
from pysar_core.codec import _aac
from pysar_core.codec.audio import Audio, SampleArray
from pysar_core.errors import FormatError, UnsupportedError

HEADER_SIZE = 7
CRC_SIZE = 2
ID3_HEADER_SIZE = 10
# The samples of a frame of the AAC core. SBR doubles them.
CORE_FRAME_SAMPLES = 1024
# The frames info() decodes to learn the decoder's rate and samples per frame.
PROBED_FRAMES = 2
# NintendoWare's AAC encoder delays the audio by 1600 samples of the AAC core: 1024 for the transform's overlap and 576
# of look-ahead. In Paper Mario: Color Splash the music starts 1600 samples into the decoder's output. Loop seams line
# up 1600 samples after the archive's positions too.
NINTENDOWARE_ENCODER_DELAY = 1600
# Frames per chunk when decode() uses threads, and the frames each chunk decodes again before its own
CHUNK_FRAMES = 256
OVERLAP_FRAMES = 1
MAGIC = "ADTS"
# FAAD2 puts out the channels of ADTS channel configurations 3 to 6 in the order of their elements: the centre first,
# then the pairs and the LFE last. The decoder's channels of each configuration in WAV order:
WAV_ORDERS = {3: [1, 2, 0], 4: [1, 2, 0, 3], 5: [1, 2, 0, 3, 4], 6: [1, 2, 0, 5, 3, 4]}


@dataclass(frozen=True, slots=True)
class AacInfo:
    sample_rate: int
    channel_count: int
    sample_count: int


class DamagedAacError(FormatError):
    """A frame of an ADTS file is damaged or cut short.

    Attributes:
        frame: The index of the first frame that can't be decoded.
        audio: The frames before it, decoded and without the encoder delay. None from info() and frame_count(), and
            when no audio comes before the damage.
    """

    def __init__(self, message: str, *, frame: int, offset: int, code: str | None = None) -> None:
        super().__init__(message, offset=offset, code=code)
        self.frame = frame
        self.audio: Audio | None = None


@dataclass(frozen=True, slots=True)
class AdtsFile:
    """The bytes of a standalone ADTS file, opened as a stream of its own."""

    data: bytes


@dataclass(slots=True)
class _Frames:
    start: int
    # The end offset of each intact frame
    ends: list[int]
    damage: DamagedAacError | None

    def offset(self, frame: int) -> int:
        return self.ends[frame - 1] if frame else self.start


def is_adts(data: Buffer) -> bool:
    """Tell whether data starts with an ADTS frame header, after any ID3v2 tag."""
    with memoryview(data) as view, view.cast("B") as raw:
        start = _id3_size(raw)
        return start + HEADER_SIZE <= len(raw) and _has_sync(raw, start)


def frame_count(data: Buffer) -> int:
    """Count a file's ADTS frames, checking that they fill it up to any zero padding.

    Raises:
        DamagedAacError: If a frame header is missing or a frame runs past the end.
        UnsupportedError: If a frame holds more than one raw data block.
    """
    with memoryview(data) as view, view.cast("B") as raw:
        frames = _scan(raw)

    if frames.damage is not None:
        raise frames.damage

    return len(frames.ends)


def info(data: Buffer, encoder_delay: int = 0) -> AacInfo:
    """Read the sample rate, channel count and sample count without decoding more than two frames.

    Args:
        encoder_delay: Samples of the AAC core to leave out at the start.

    Raises:
        DamagedAacError: If a frame is damaged.
        FormatError: If the file is shorter than the encoder delay.
        UnsupportedError: If a frame holds more than one raw data block.
    """
    with memoryview(data) as view, view.cast("B") as raw:
        frames = _scan(raw)
        if frames.damage is not None:
            raise frames.damage

        probed = min(PROBED_FRAMES, len(frames.ends))
        pcm, sample_rate, channel_count, decoded, problem = _aac.decode(
            raw[frames.start : frames.ends[probed - 1]], probed
        )

    if problem is not None:
        raise DamagedAacError(f"ADTS frame {decoded} {problem}", frame=decoded, offset=frames.offset(decoded))

    frame_samples = len(pcm) // 2 // channel_count // probed
    sample_count = len(frames.ends) * frame_samples
    return AacInfo(sample_rate, channel_count, sample_count - _delay(sample_count, frame_samples, encoder_delay))


def decode(data: Buffer, encoder_delay: int = 0) -> Audio:
    """Decode a whole ADTS file.

    Args:
        encoder_delay: Samples of the AAC core to leave out at the start.

    Raises:
        DamagedAacError: If a frame is damaged. Its audio holds the frames before it.
        FormatError: If the file is shorter than the encoder delay.
        UnsupportedError: If a frame holds more than one raw data block.
    """
    with memoryview(data) as view, view.cast("B") as raw:
        frames = _scan(raw)
        pcm, sample_rate, channel_count, decoded, problem = _decoded(raw, frames)
        configuration = (raw[frames.start + 2] & 0x01) << 2 | raw[frames.start + 3] >> 6

    damage = frames.damage
    if problem is not None:
        damage = DamagedAacError(f"ADTS frame {decoded} {problem}", frame=decoded, offset=frames.offset(decoded))

    samples = array("h")
    samples.frombytes(pcm)
    sample_count = len(samples) // channel_count if decoded else 0
    order = WAV_ORDERS.get(configuration, [])
    if len(order) != channel_count:
        order = list(range(channel_count))
    if damage is None:
        skipped = _delay(sample_count, sample_count // decoded, encoder_delay)
        return _audio(samples, sample_rate, order, skipped)

    skipped = encoder_delay * sample_count // decoded // CORE_FRAME_SAMPLES if decoded else 0
    if sample_count > skipped:
        damage.audio = _audio(samples, sample_rate, order, skipped)
    raise damage


def _decoded(raw: memoryview, frames: _Frames) -> tuple[bytes, int, int, int, str | None]:
    """Decode the intact frames like one _aac.decode() call, in chunks on threads when there are many.

    Damage, SBR and a channel count that changes between chunks fall back to one call. Chunks of those aren't known to
    decode like the whole. Files whose first frames have SBR decode in one call from the start.
    """
    count = len(frames.ends)
    whole = raw[frames.start : frames.ends[-1]]
    if count < 2 * CHUNK_FRAMES or _starts_with_sbr(raw, frames):
        return _aac.decode(whole, 0)

    firsts = range(0, count, CHUNK_FRAMES)
    with ThreadPoolExecutor(min(len(firsts), os.cpu_count() or 1)) as pool:
        chunks = list(pool.map(partial(_chunk, raw, frames), firsts))

    _, sample_rate, channel_count, _, _ = chunks[0]
    frame_bytes = CORE_FRAME_SAMPLES * channel_count * 2
    pieces = []
    for first, (pcm, rate, channels, decoded, problem) in zip(firsts, chunks, strict=True):
        overlap = min(first, OVERLAP_FRAMES)
        expected = min(count, first + CHUNK_FRAMES) - first + overlap
        same = (rate, channels, len(pcm)) == (sample_rate, channel_count, decoded * frame_bytes)
        if problem is not None or decoded != expected or not same:
            return _aac.decode(whole, 0)
        pieces.append(memoryview(pcm)[overlap * frame_bytes :])

    return b"".join(pieces), sample_rate, channel_count, count, None


def _starts_with_sbr(raw: memoryview, frames: _Frames) -> bool:
    pcm, _, channel_count, decoded, _ = _aac.decode(raw[frames.start : frames.ends[PROBED_FRAMES - 1]], PROBED_FRAMES)
    return len(pcm) > decoded * CORE_FRAME_SAMPLES * channel_count * 2


def _chunk(raw: memoryview, frames: _Frames, first: int) -> tuple[bytes, int, int, int, str | None]:
    begin = max(0, first - OVERLAP_FRAMES)
    end = min(len(frames.ends), first + CHUNK_FRAMES)
    return _aac.decode(raw[frames.offset(begin) : frames.ends[end - 1]], end - begin)


def _audio(samples: SampleArray, sample_rate: int, order: list[int], skipped: int) -> Audio:
    """Split interleaved samples into channels, taking the decoder's channels in order."""
    channel_count = len(order)
    start = skipped * channel_count
    return Audio([samples[start + channel :: channel_count] for channel in order], sample_rate)


def _delay(sample_count: int, frame_samples: int, encoder_delay: int) -> int:
    """Convert the encoder delay to samples of the decoder's output, which SBR doubles."""
    skipped = encoder_delay * frame_samples // CORE_FRAME_SAMPLES
    if skipped > sample_count:
        raise FormatError(f"ADTS data of {sample_count} samples is shorter than its encoder delay of {skipped}")

    return skipped


def _scan(raw: memoryview) -> _Frames:
    """Find the intact frames, stopping at the first damaged one.

    Raises:
        DamagedAacError: If the first frame is damaged.
        FormatError: If there are no frames at all.
        UnsupportedError: If a frame holds more than one raw data block.
    """
    frames = _Frames(_id3_size(raw), [], None)
    offset = frames.start
    size = len(raw)
    while offset < size:
        frame = len(frames.ends)
        if offset + 1 >= size or not _has_sync(raw, offset):
            if not any(raw[offset:]):
                break
            frames.damage = DamagedAacError(f"ADTS frame {frame} has no header", frame=frame, offset=offset)
            break

        if offset + HEADER_SIZE > size:
            frames.damage = DamagedAacError(
                f"ADTS frame {frame} header is cut short", frame=frame, offset=offset, code="truncated"
            )
            break

        protected = not raw[offset + 1] & 0x01
        length = (raw[offset + 3] & 0x03) << 11 | raw[offset + 4] << 3 | raw[offset + 5] >> 5
        blocks = (raw[offset + 6] & 0x03) + 1
        if blocks != 1:
            raise UnsupportedError(f"ADTS frame {frame} holds {blocks} raw data blocks, expected 1", offset=offset)
        if length < HEADER_SIZE + protected * CRC_SIZE:
            frames.damage = DamagedAacError(
                f"ADTS frame {frame} claims {length} bytes, less than its header", frame=frame, offset=offset
            )
            break
        if offset + length > size:
            frames.damage = DamagedAacError(
                f"ADTS frame {frame} of {length} bytes is cut short at {size - offset}",
                frame=frame,
                offset=offset,
                code="truncated",
            )
            break

        offset += length
        frames.ends.append(offset)

    if frames.damage is not None and not frames.ends:
        raise frames.damage
    if not frames.ends:
        raise FormatError("ADTS data has no frames")

    return frames


def _has_sync(raw: memoryview, offset: int) -> bool:
    # MPEG audio frames share the sync word. ADTS has layer 0.
    return raw[offset] == 0xFF and raw[offset + 1] & 0xF6 == 0xF0


def _id3_size(raw: memoryview) -> int:
    """Measure an ID3v2 tag at the start, which some tools write before the first frame."""
    if len(raw) < ID3_HEADER_SIZE or bytes(raw[:3]) != b"ID3":
        return 0

    size = 0
    # A synchsafe integer: 7 bits per byte
    for byte in raw[6:10]:
        size = size << 7 | byte & 0x7F
    footer = ID3_HEADER_SIZE if raw[5] & 0x10 else 0
    return ID3_HEADER_SIZE + size + footer
