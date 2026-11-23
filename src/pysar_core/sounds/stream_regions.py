"""Read and rewrite the regions of 3DS, Wii U and Switch stream files.

A region is a part of a stream that the game plays on its own. Game code picks regions by number from a callback when
the current one ends, like 3D World's circus music moving to its next part. Regions are numbered from 0 in the file's
order. Switch games can also look a region up by its name, which every region record has room for. Most callers want
stream_regions() and with_regions(). Edits that record history live in model.stream_regions.

end is exclusive. The runtime moves on when playback reaches it. Nintendo's tools write touching regions with a gap of
one sample, an end of 290945 before a start of 290946. Pysar keeps that gap where a file uses it (touch_gap()).

Each region stores a decoder state per channel for the game to start decoding DSP-ADPCM there. Nintendo's tools store
the predictor and scale of the frame holding the start, and as "history" the residuals of the two samples before it:
their nibbles shifted by their frames' scale. That matches every channel of 3D World's region streams exactly, while
the decoded samples don't. with_regions() writes the same. PCM streams store zeros, since the runtime reads the states
only for DSP-ADPCM.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from itertools import pairwise

from pysar_core.binary import Buffer
from pysar_core.codec import dsp_adpcm
from pysar_core.errors import EditError, UnsupportedError
from pysar_core.formats.nw import stm, wav
from pysar_core.formats.nw.common import DspAdpcmLoopParam, Reference
from pysar_core.platform import Family, Platform

REGION_FAMILIES = (Family.CTR, Family.CAFE)
# Where game code looks regions up by name (nn::atk's SoundArchivePlayer::ReadStreamSoundRegionDataInfo)
NAMED_REGION_PLATFORMS = (Platform.SWITCH,)

# StreamSoundInfo counts regions in a byte
REGION_LIMIT = 0xFF

# Where 3D World's streams start their regions, past the REGN block's header
_FIRST_REGION = Reference(0, 0x18)

_NIBBLE_SIGN = 8
_NIBBLE_RANGE = 16
_SCALE_MASK = 0x0F

Ranges = Sequence[tuple[int, int]]


@dataclass(frozen=True, slots=True)
class StreamRegion:
    """One region of a stream. start and end count samples per channel. end is exclusive."""

    index: int
    start: int
    end: int
    sample_rate: int
    name: str = ""

    @property
    def length(self) -> int:
        return self.end - self.start

    @property
    def start_seconds(self) -> float:
        return self.start / self.sample_rate

    @property
    def end_seconds(self) -> float:
        return self.end / self.sample_rate


def stream_regions(data: Buffer) -> list[StreamRegion]:
    """Read a stream file's regions without decoding its samples."""
    stream = stm.read(data)
    rate = stream.info.sample_rate
    return [
        StreamRegion(index, region.start, region.end, rate, region.name) for index, region in enumerate(stream.regions)
    ]


def region_labels(regions: Sequence[StreamRegion]) -> list[str]:
    """Label regions for marker files: by name, or like "Region 0" when unnamed."""
    return [region.name or f"Region {region.index}" for region in regions]


def stored_names(data: Buffer) -> list[bytes]:
    """Return each region's name field as stored, for with_regions() to keep it byte for byte."""
    return [region.stored_name for region in stm.read(data).regions]


def names_regions(platform: Platform) -> bool:
    """Whether the platform's games look regions up by name."""
    return platform in NAMED_REGION_PLATFORMS


def stored_name(name: str) -> bytes:
    """Return a region name as the 64 bytes a region record stores.

    Raises:
        EditError: If the name doesn't fit or holds a zero byte.
    """
    try:
        return stm.region_name_bytes(name)
    except ValueError as error:
        raise EditError(str(error)) from error


def regions_supported(data: Buffer) -> bool:
    """Whether the stream file's version and encoding can hold regions."""
    return _unsupported(stm.read(data)) is None


def touch_gap(regions: Iterable[tuple[int, int]]) -> int:
    """Return 1 where touching regions leave a sample between them, as Nintendo's tools write them, else 0."""
    pairs = list(regions)
    gaps = {after[0] - before[1] for before, after in pairwise(pairs)}
    return 1 if 1 in gaps and 0 not in gaps else 0


def snapped(ranges: Iterable[tuple[int, int]], sample_count: int) -> list[tuple[int, int]]:
    """Move each start and end into the stream. Any sample is a legal place for either."""
    return [(_snap(start, sample_count), _snap(end, sample_count)) for start, end in ranges]


def check_regions(ranges: Ranges, sample_count: int) -> None:
    """Check regions against what the runtime and Pysar's editing allow.

    The runtime takes any start and end within the stream. Pysar also keeps them in order without overlaps, like every
    retail stream, so that each region's number says where it plays.

    Raises:
        EditError: Naming the first region at fault.
    """
    if len(ranges) > REGION_LIMIT:
        raise EditError(f"a stream holds at most {REGION_LIMIT} regions, got {len(ranges)}")

    previous_end = 0
    for index, (start, end) in enumerate(ranges):
        if not 0 <= start < end <= sample_count:
            if start >= end:
                raise EditError(f"region {index} would be empty: it starts at sample {start} and ends at {end}")
            raise EditError(f"region {index} ({start}-{end}) is outside the stream's {sample_count} samples")

        if start < previous_end:
            before = index - 1
            raise EditError(f"region {index} starts at sample {start}, before region {before} ends at {previous_end}")

        previous_end = end


def with_regions(data: Buffer, ranges: Ranges, names: Sequence[bytes] | None = None) -> bytes:
    """Return the stream file with these regions and decoder states recomputed from its samples.

    Ranges are snapped into the stream first. No ranges removes the REGN block.

    Args:
        names: The stored name field of each range, like stored_names() and stored_name() give them. None leaves every
            region unnamed.

    Raises:
        UnsupportedError: If the file's version or encoding can't hold regions.
        EditError: If the regions overlap, are empty or too many.
    """
    stream = stm.read(data)
    info = stream.info
    ranges = snapped(ranges, info.frame_count)
    if names is None:
        names = [bytes(stm.REGION_NAME_SIZE)] * len(ranges)
    elif len(names) != len(ranges):
        raise ValueError(f"got {len(names)} region names for {len(ranges)} regions")

    if ranges:
        reason = _unsupported(stream)
        if reason is not None:
            raise UnsupportedError(reason)

    check_regions(ranges, info.frame_count)
    stream.regions = [_region(stream, start, end, name) for (start, end), name in zip(ranges, names, strict=True)]
    offset = info.region_data_offset
    if not ranges:
        offset = Reference()
    elif offset.is_null:
        offset = _FIRST_REGION
    stream.info = replace(info, region_data_offset=offset)
    return stm.write(stream)


def _unsupported(stream: stm.Stream) -> str | None:
    platform = stream.platform.value
    if not stm.REGIONS.available_in(stream.version) and not stream.region_fields:
        since = stm.REGIONS.since_in(stream.version)
        return f"{platform} streams of version {stream.version} have no regions, they came with version {since}"

    encoding = stream.info.encode_method
    if encoding not in (wav.ENCODING_DSP_ADPCM, wav.ENCODING_PCM16, wav.ENCODING_PCM8):
        return "IMA-ADPCM streams can't have regions"

    slots = _state_slots(stream)
    if len(stream.channels) > slots:
        channels = len(stream.channels)
        return f"regions of {platform} streams hold decoder states for {slots} channels, the stream has {channels}"

    if encoding == wav.ENCODING_DSP_ADPCM and not _whole_frames(stream.info):
        return f"blocks of {stream.info.one_block_samples} samples don't hold whole DSP-ADPCM frames"

    return None


def _state_slots(stream: stm.Stream) -> int:
    more = stm.MORE_REGION_CHANNELS.available_in(stream.version)
    return 2 * stm.REGION_CHANNELS if more else stm.REGION_CHANNELS


def _whole_frames(info: stm.StreamSoundInfo) -> bool:
    frames, rest = divmod(info.one_block_samples, dsp_adpcm.SAMPLES_PER_FRAME)
    return not rest and frames * dsp_adpcm.FRAME_SIZE == info.one_block_bytes


def _snap(sample: float, sample_count: int) -> int:
    # Positions from the app may arrive as floats
    return min(max(round(sample), 0), sample_count)


def _region(stream: stm.Stream, start: int, end: int, name: bytes) -> stm.RegionInfo:
    states = [DspAdpcmLoopParam() for _ in range(_state_slots(stream))]
    if stream.info.encode_method == wav.ENCODING_DSP_ADPCM:
        for channel in range(len(stream.channels)):
            states[channel] = _state(stream, channel, start)

    first = tuple(states[: stm.REGION_CHANNELS])
    rest = states[stm.REGION_CHANNELS :] or [DspAdpcmLoopParam() for _ in range(stm.REGION_CHANNELS)]
    return stm.RegionInfo(start, end, first, tuple(rest), name)


def _state(stream: stm.Stream, channel: int, start: int) -> DspAdpcmLoopParam:
    header = _frame(stream, channel, start // dsp_adpcm.SAMPLES_PER_FRAME)[0]
    return DspAdpcmLoopParam(header, _residual(stream, channel, start - 1), _residual(stream, channel, start - 2))


def _residual(stream: stm.Stream, channel: int, sample: int) -> int:
    if sample < 0:
        return 0

    number, index = divmod(sample, dsp_adpcm.SAMPLES_PER_FRAME)
    frame = _frame(stream, channel, number)
    byte = frame[dsp_adpcm.HEADER_SIZE + index // 2]
    nibble = byte >> 4 if index % 2 == 0 else byte & 0x0F
    if nibble >= _NIBBLE_SIGN:
        nibble -= _NIBBLE_RANGE
    return nibble << (frame[0] & _SCALE_MASK)


def _frame(stream: stm.Stream, channel: int, number: int) -> bytes:
    info = stream.info
    per_block = info.one_block_samples // dsp_adpcm.SAMPLES_PER_FRAME
    block, frame = divmod(number, per_block)
    last = block == info.block_count - 1
    size = info.last_block_padded_bytes if last else info.one_block_bytes
    offset = block * info.one_block_bytes * len(stream.channels) + channel * size + frame * dsp_adpcm.FRAME_SIZE
    return bytes(stream.sample_data[offset : offset + dsp_adpcm.FRAME_SIZE])
