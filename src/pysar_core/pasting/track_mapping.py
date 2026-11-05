"""Validate sequence-track groups for separate stereo stream tracks.

picked_stream_tracks() checks target channel limits and source track IDs. Every sequence track can appear in at most one
group. Unselected tracks still execute during rendering but remain silent. Notes identify omitted audible tracks.
"""

from collections import Counter
from collections.abc import Sequence
from typing import NamedTuple

from pysar_core.codec.nw4r import BETA_MAX_CHANNELS
from pysar_core.errors import ArgumentError
from pysar_core.formats import FileKind
from pysar_core.formats.nw4r import rstm
from pysar_core.model import SoundArchive
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.items import SequenceSound, Sound, StreamSound, describe
from pysar_core.pasting.track_info import SequenceTracks, sequence_tracks
from pysar_core.platform import Family
from pysar_core.sequence.commands import TRACKS

STEREO = 2


StreamTracks = tuple[tuple[int, ...], ...]


class PickedTracks(NamedTuple):
    """Validated stream-track groups and notes about omitted source tracks.

    tracks is None when every sequence track belongs in one stereo stream track.
    """

    tracks: StreamTracks | None
    notes: list[str]


def picked_stream_tracks(
    source: SoundArchive,
    old: Sound,
    target: SoundArchive,
    kind: type[Sound],
    stream_tracks: Sequence[Sequence[int]] | None,
) -> PickedTracks:
    """Validate a sequence-to-stream mapping and report omitted audible tracks.

    Raises:
        ArgumentError: If groups are empty or repeat a track or exceed target limits. Unknown track IDs also fail.
    """
    if stream_tracks is None:
        return PickedTracks(None, [])

    if not isinstance(old, SequenceSound) or kind is not StreamSound:
        raise ArgumentError(
            f"stream tracks require sequence-to-stream conversion, got {type(old).__name__} to {kind.__name__}"
        )

    picked = tuple(_group(group) for group in stream_tracks)
    if not picked:
        raise ArgumentError(f"expected at least one stream track, got {picked!r}")

    for index, group in enumerate(picked):
        if not group:
            raise ArgumentError(f"stream track {index} has no sequence tracks")

    most = most_stream_tracks(target)
    if len(picked) > most:
        raise ArgumentError(f"expected at most {most} tracks for {target.platform.value} streams, got {len(picked)}")

    counted = Counter(number for group in picked for number in group)
    twice = sorted(number for number, count in counted.items() if count > 1)
    if twice:
        raise ArgumentError(f"track {twice[0]} of sound {old.name!r} appears in more than one stream-track position")

    played = sequence_tracks(old, source)
    _check_played(old, played, sorted(counted))
    return PickedTracks(picked, _left_out(old, played, set(counted)))


def _left_out(old: SequenceSound, played: SequenceTracks, picked: set[int]) -> list[str]:
    missing = [track.track for track in played.tracks if track.notes and track.track not in picked]
    if not missing:
        return []

    return [f"no stream track plays {_tracks(missing)} of {describe(old)}"]


def most_stream_tracks(target: SoundArchive) -> int:
    """Return the target's maximum count of stereo stream tracks."""
    capabilities = capabilities_of(target)
    most = min(capabilities.stream_tracks, capabilities.stream_channels // STEREO)
    if target.family is Family.NW4R:
        version = target.target.version(FileKind.STREAM)
        if not rstm.ADPC_BLOCK.available_in(version):
            most = min(most, BETA_MAX_CHANNELS // STEREO)

    return most


def _group(value: object) -> tuple[int, ...]:
    if isinstance(value, str | bytes) or not isinstance(value, Sequence):
        raise ArgumentError(f"expected a sequence of track numbers, got {value!r}")

    return tuple(_track_number(each) for each in value)


def _track_number(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ArgumentError(f"expected an integer track number, got {value!r}")

    return value


def _check_played(old: SequenceSound, played: SequenceTracks, numbers: list[int]) -> None:
    for number in numbers:
        if number in played:
            continue

        if 0 <= number < TRACKS and old.track_flags >> number & 1:
            raise ArgumentError(f"sound {old.name!r} never opens track {number}. Available: {_tracks(list(played))}")

        raise ArgumentError(f"sound {old.name!r} has no track {number}. Available: {_tracks(list(played))}")


def _tracks(numbers: list[int]) -> str:
    if not numbers:
        return "no tracks"

    if len(numbers) == 1:
        return f"track {numbers[0]}"

    *first, last = numbers
    return f"tracks {', '.join(map(str, first))} and {last}"
