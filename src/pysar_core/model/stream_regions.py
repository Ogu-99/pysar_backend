"""Edit the regions of 3DS, Wii U and Switch stream sounds through archive history.

Each function records one undoable edit and returns the regions as stored. Starts and ends snap into the stream, and
the decoder states follow from its samples (sounds.stream_regions). Regions belong to the stream file, so every sound
sharing it sees the change.

Regions are numbered from 0, like game code numbers them. Safe mode keeps the count of a game stream's regions, since
the game picks them by number. Moving where they start and end stays allowed. Switch games also find regions by name.
Every edit keeps a region's name with it, and safe mode keeps the names of the game's regions.

kept_regions() decides what Replace audio does with the old regions.
"""

import enum
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from pysar_core.binary import Buffer
from pysar_core.errors import EditError, FormatError, RenderError, UnsupportedError
from pysar_core.filesystem import StrPath
from pysar_core.formats import markers
from pysar_core.formats.nw import stm
from pysar_core.model.archive import SoundArchive
from pysar_core.model.edit_checks import check_references_to
from pysar_core.model.external_files import ExternalFiles
from pysar_core.model.items import StreamFileType, StreamSound, describe
from pysar_core.model.sources import file_data
from pysar_core.model.stream_info import update_stream_info
from pysar_core.sounds import stream_regions
from pysar_core.sounds.stream_regions import StreamRegion, stored_name
from pysar_core.versions import Version

Edge = Literal["start", "end"]
_UNNAMED = bytes(stm.REGION_NAME_SIZE)


class KeptRegions(enum.Enum):
    """What Replace audio does with the old stream's regions.

    AUTO keeps them at the same times when the new audio lasts past the last region, else scales them.
    """

    AUTO = "auto"
    SAME_TIMES = "same-times"
    SCALED = "scaled"
    NONE = "none"


@dataclass(frozen=True, slots=True)
class RegionsKept:
    """How many regions a replacement kept, and how. dropped counts the ones past the new audio's end."""

    how: KeptRegions
    kept: int
    dropped: int


def has_regions_format(archive: SoundArchive) -> bool:
    """Whether the archive's streams come in a format with regions at all."""
    return archive.family in stream_regions.REGION_FAMILIES


def regions_of(
    archive: SoundArchive, sound: StreamSound, directory: ExternalFiles | StrPath | None = None
) -> list[StreamRegion]:
    """Read a stream sound's regions. Formats without regions give none."""
    if not _plays_region_stream(archive, sound):
        return []

    return stream_regions.stream_regions(file_data(archive, sound, directory))


def can_have_regions(archive: SoundArchive, sound: StreamSound) -> bool:
    """Whether the sound's stream file can hold regions. False when it can't be read."""
    if not _plays_region_stream(archive, sound):
        return False

    try:
        return stream_regions.regions_supported(file_data(archive, sound, None))
    except (RenderError, FormatError, UnsupportedError):
        return False


def names_regions(archive: SoundArchive) -> bool:
    """Whether the archive's game looks regions up by name, so that naming them means something."""
    return has_regions_format(archive) and stream_regions.names_regions(archive.platform)


def set_regions(
    archive: SoundArchive,
    sound: StreamSound,
    ranges: Sequence[tuple[int, int]],
    *,
    names: Sequence[str] | None = None,
    label: str | None = None,
) -> list[StreamRegion]:
    """Replace all regions with these (start, end) sample ranges.

    Args:
        names: A name for each range. None keeps the names the regions have by number, and new ones get none.
    """
    count = len(ranges)
    if names is None:
        stored = _names(archive, sound)[:count]
        stored += [_UNNAMED] * (count - len(stored))
    else:
        stored = _stored_names(archive, names, count)

    what = f"Set the {count} regions" if count != 1 else "Set the region"
    return _store(archive, sound, ranges, stored, label or f"{what} of {describe(sound)}")


def rename_region(archive: SoundArchive, sound: StreamSound, index: int, name: str) -> list[StreamRegion]:
    """Name a region, or take its name away with an empty one.

    Raises:
        UnsupportedError: If the archive's game doesn't look regions up by name.
        EditError: If the name doesn't fit in the 63 bytes a region has for it.
    """
    if not names_regions(archive):
        raise UnsupportedError(f"{archive.platform.value} games don't find regions by name")

    regions = _ranges(archive, sound)
    _check_index(sound, regions, index)
    names = _names(archive, sound)
    names[index] = stored_name(name)
    what = f"Rename region {index}" if name else f"Take the name of region {index}"
    return _store(archive, sound, regions, names, f"{what} of {describe(sound)}")


def split_region(archive: SoundArchive, sound: StreamSound, sample: int) -> list[StreamRegion]:
    """Split the region playing at a sample in two. The second one starts there and has no name."""
    regions = _ranges(archive, sound)
    index = next((index for index, (start, end) in enumerate(regions) if start <= sample < end), None)
    if index is None:
        raise EditError(f"no region of {describe(sound)} plays sample {sample}")

    start, end = regions[index]
    gap = stream_regions.touch_gap(regions)
    if not start + gap < sample:
        raise EditError(f"can't split region {index} at its start (sample {start})")

    regions[index : index + 1] = [(start, sample - gap), (sample, end)]
    names = _names(archive, sound)
    names.insert(index + 1, _UNNAMED)
    return _store(archive, sound, regions, names, f"Split region {index} of {describe(sound)}")


def merge_regions(archive: SoundArchive, sound: StreamSound, index: int) -> list[StreamRegion]:
    """Merge a region with the next one. A gap between them becomes part of the region.

    The merged region keeps the first one's name, or the second one's when the first has none.
    """
    regions = _ranges(archive, sound)
    if not 0 <= index < len(regions) - 1:
        raise EditError(f"{describe(sound)} has no regions {index} and {index + 1} to merge")

    regions[index : index + 2] = [(regions[index][0], regions[index + 1][1])]
    names = _names(archive, sound)
    first, second = names[index : index + 2]
    names[index : index + 2] = [first if any(first) else second]
    return _store(archive, sound, regions, names, f"Merge regions {index} and {index + 1} of {describe(sound)}")


def delete_region(archive: SoundArchive, sound: StreamSound, index: int) -> list[StreamRegion]:
    """Delete a region and its name. The ones after it move down a number."""
    regions = _ranges(archive, sound)
    _check_index(sound, regions, index)
    del regions[index]
    names = _names(archive, sound)
    del names[index]
    return _store(archive, sound, regions, names, f"Delete region {index} of {describe(sound)}")


def move_boundary(archive: SoundArchive, sound: StreamSound, index: int, edge: Edge, sample: int) -> list[StreamRegion]:
    """Move where a region starts or ends.

    A neighbor that touches the edge moves with it and keeps the file's gap between touching regions. Moving past a
    neighbor's other edge is refused.
    """
    regions = _ranges(archive, sound)
    _check_index(sound, regions, index)
    gap = stream_regions.touch_gap(regions)
    start, end = regions[index]
    if edge == "start":
        regions[index] = (sample, end)
        if index > 0 and regions[index - 1][1] >= start - gap:
            regions[index - 1] = (regions[index - 1][0], sample - (start - regions[index - 1][1]))
    else:
        regions[index] = (start, sample)
        if index + 1 < len(regions) and regions[index + 1][0] <= end + gap:
            regions[index + 1] = (sample + (regions[index + 1][0] - end), regions[index + 1][1])

    label = f"Move the {edge} of region {index} of {describe(sound)}"
    return _store(archive, sound, regions, _names(archive, sound), label)


def regions_from_file(archive: SoundArchive, sound: StreamSound, source: StrPath) -> list[StreamRegion]:
    """Replace the regions with the ones a WAV file's markers or an Audacity label file marks.

    A WAV file without markers reads the label file next to it, of the same name with .txt. Where the game looks
    regions up by name, the labels become their names.
    """
    info = _info(archive, sound)
    found = markers.read_markers(source)
    labeled = markers.labeled_ranges_of(found, info.sample_rate, info.frame_count)
    if not labeled:
        raise EditError(f"{markers.source_name(source)} marks no regions")

    ranges = [(start, end) for start, end, _ in labeled]
    names = [_UNNAMED] * len(labeled)
    if names_regions(archive):
        names = _stored_names(archive, [label for _, _, label in labeled], len(labeled))

    return _store(archive, sound, ranges, names, f"Set the regions of {describe(sound)} from a file")


def kept_regions(
    old: Buffer, new: Buffer, how: KeptRegions | Sequence[tuple[int, int]]
) -> tuple[bytes, RegionsKept | None]:
    """Give a new stream file the old one's regions, at the same times or scaled to the new length.

    Regions starting past the new end are dropped and one reaching past it ends there. The kept ones keep their names.
    Explicit ranges replace the old regions and take the old names by number. Returns the new file and what was kept,
    None when the old file had no regions to keep.
    """
    old_names = stream_regions.stored_names(old)
    if not isinstance(how, KeptRegions):
        names = old_names[: len(how)] + [_UNNAMED] * (len(how) - len(old_names))
        return stream_regions.with_regions(new, how, names), None

    regions = stream_regions.stream_regions(old)
    if not regions:
        return bytes(new), None

    old_count = stm.read(old).info.frame_count
    new_info = stm.read(new).info
    ranges, kept = kept_ranges(regions, old_count, new_info.frame_count, new_info.sample_rate, how)
    # kept_ranges() keeps the regions in order and drops only the ones past the new end
    return stream_regions.with_regions(new, ranges, old_names[: len(ranges)]), kept


def kept_ranges(
    regions: Sequence[StreamRegion], old_count: int, new_count: int, new_rate: int, how: KeptRegions
) -> tuple[list[tuple[int, int]], RegionsKept]:
    """Work out where regions go in new audio of new_count samples at new_rate. Doesn't touch a file.

    Returns the (start, end) ranges and what kept_regions() reports.
    """
    if how is KeptRegions.NONE or not regions:
        return [], RegionsKept(KeptRegions.NONE, 0, len(regions))

    if how is KeptRegions.AUTO:
        fits = regions[-1].end_seconds * new_rate <= new_count
        how = KeptRegions.SAME_TIMES if fits else KeptRegions.SCALED

    if how is KeptRegions.SAME_TIMES:
        moved = [(round(region.start_seconds * new_rate), round(region.end_seconds * new_rate)) for region in regions]
    else:
        scale = new_count / old_count
        moved = [(round(region.start * scale), round(region.end * scale)) for region in regions]

    ranges = [(start, min(end, new_count)) for start, end in moved if start < new_count]
    return ranges, RegionsKept(how, len(ranges), len(regions) - len(ranges))


def regions_file(archive: SoundArchive, sound: StreamSound) -> bytes | None:
    """Return the stream file a sound plays when it has regions to keep. None without regions or a readable file."""
    if not _plays_region_stream(archive, sound):
        return None

    try:
        data = file_data(archive, sound, None)
        return data if stream_regions.stream_regions(data) else None
    except (RenderError, FormatError):
        # A missing or damaged file has no regions to keep
        return None


def kept_version(old: Buffer) -> Version:
    """Return the version to encode new audio at to keep the old file's regions.

    3DS streams are encoded at version 2.0, before regions. The old file's version has them.
    """
    return stm.read(old).version


def _store(
    archive: SoundArchive, sound: StreamSound, ranges: Sequence[tuple[int, int]], names: Sequence[bytes], label: str
) -> list[StreamRegion]:
    check_references_to(archive, sound)
    _check_region_stream(archive, sound)
    file = sound.file
    assert file is not None
    data = stream_regions.with_regions(file_data(archive, sound, None), ranges, names)
    with archive.history.edit(label):
        archive.replace_file_data(file, data)
        for user in archive.users(file):
            if isinstance(user, StreamSound) and user.file_type is StreamFileType.STREAM:
                update_stream_info(archive, user, data)

    return stream_regions.stream_regions(data)


def _ranges(archive: SoundArchive, sound: StreamSound) -> list[tuple[int, int]]:
    _check_region_stream(archive, sound)
    return [(region.start, region.end) for region in regions_of(archive, sound)]


def _names(archive: SoundArchive, sound: StreamSound) -> list[bytes]:
    _check_region_stream(archive, sound)
    return stream_regions.stored_names(file_data(archive, sound, None))


def _stored_names(archive: SoundArchive, names: Sequence[str], count: int) -> list[bytes]:
    if len(names) != count:
        raise EditError(f"got {len(names)} region names for {count} regions")

    if any(names) and not names_regions(archive):
        raise UnsupportedError(f"{archive.platform.value} games don't find regions by name")

    return [stored_name(name) for name in names]


def _info(archive: SoundArchive, sound: StreamSound) -> stm.StreamSoundInfo:
    _check_region_stream(archive, sound)
    return stm.read(file_data(archive, sound, None)).info


def _check_index(sound: StreamSound, regions: Sequence[tuple[int, int]], index: int) -> None:
    if not 0 <= index < len(regions):
        raise EditError(f"{describe(sound)} has no region {index}, it has {len(regions)}")


def _check_region_stream(archive: SoundArchive, sound: StreamSound) -> None:
    if not has_regions_format(archive):
        raise UnsupportedError(f"{archive.platform.value} streams have no regions")

    if sound.file is None or sound.file_type is not StreamFileType.STREAM:
        raise EditError(f"{describe(sound)} plays no stream file with regions")


def _plays_region_stream(archive: SoundArchive, sound: StreamSound) -> bool:
    return has_regions_format(archive) and sound.file is not None and sound.file_type is StreamFileType.STREAM
