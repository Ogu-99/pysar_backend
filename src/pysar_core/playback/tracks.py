"""Resolve playable track numbers and map selections to channels or masks.

stream_tracks() and sequence_tracks() provide the indexes accepted by playback and export options. Stream selection
retains channels in their stored order. Sequence selection mutes audio without removing track control flow.
"""

from collections.abc import Collection, Sequence

from pysar_core.codec.audio import Audio
from pysar_core.errors import NotFoundError, UnsupportedError
from pysar_core.filesystem import StrPath
from pysar_core.formats import FileKind
from pysar_core.model import SoundArchive, sources
from pysar_core.model.external_files import ExternalFiles
from pysar_core.model.items import SequenceSound, StreamSound, describe
from pysar_core.model.sources import SoundSelector, find_sound
from pysar_core.opening import Source, open
from pysar_core.playback.sequences import track_numbers
from pysar_core.playback.sources import stream_of
from pysar_core.sequence.commands import TRACKS
from pysar_core.sequence.languages import SeqLanguage, language_of
from pysar_core.sounds import Stream, StreamTrack, sound_formats


def stream_tracks(
    source: Source, name: SoundSelector | None = None, *, directory: ExternalFiles | StrPath | None = None
) -> list[StreamTrack]:
    """Read track metadata without decoding stream samples.

    List positions are the indexes accepted by tracks=. Waves expose one track containing every channel.
    """
    opened_source = open(source)
    if isinstance(opened_source, SoundArchive):
        sound = find_sound(opened_source, name)
        if not isinstance(sound, StreamSound):
            raise UnsupportedError(f"expected a stream sound, got {describe(sound)}")

        return sources.stream_tracks(opened_source, sound, directory)

    if opened_source.kind is FileKind.STREAM and name is None:
        formats = sound_formats(opened_source.family, opened_source.platform)
        return formats.stream_tracks(opened_source.contents)

    return stream_of(opened_source, name).tracks


def sequence_tracks(source: Source, name: SoundSelector) -> list[int]:
    """List the sequence track numbers accepted by tracks=.

    NintendoWare tracks come from the sound's allocation mask. JaiSeq tracks are discovered during playback.
    A track can control other tracks without playing notes itself.
    """
    opened_source = open(source)
    if not isinstance(opened_source, SoundArchive):
        raise UnsupportedError(f"sequence track lookup requires an archive, got {opened_source.magic!r}")

    sound = find_sound(opened_source, name)
    if not isinstance(sound, SequenceSound):
        raise UnsupportedError(f"expected a sequence sound, got {describe(sound)}")

    if not isinstance(language_of(opened_source.family), SeqLanguage):
        return track_numbers(opened_source, sound)

    return track_numbers_from_mask(sound.track_flags)


def selected_channels(tracks: list[StreamTrack], picked: Collection[int]) -> list[int]:
    """Return unique channel indexes in stored order.

    Raises:
        NotFoundError: If a selected track does not exist.
        ValueError: If the selection is empty.
    """
    mask = track_mask(tracks, picked)
    channels = {channel for number, track in enumerate(tracks) if mask >> number & 1 for channel in track.channels}
    return sorted(channels)


def track_mask(tracks: list[StreamTrack], selected: Collection[int]) -> int:
    """Validate selected stream tracks and combine their mask bits."""
    return selection_mask(selected, range(len(tracks)), "stream")


def track_numbers_from_mask(mask: int) -> list[int]:
    """Expand a sequence allocation mask into ascending track indexes."""
    return [number for number in range(TRACKS) if mask >> number & 1]


def selection_mask(selected: Collection[int], numbers: Sequence[int], owner: str) -> int:
    """Validate selected track numbers and combine their mask bits.

    Args:
        numbers: Available track numbers in ascending order.
        owner: Stream or sound description used to locate selection errors.

    Raises:
        NotFoundError: If a selected track is absent from numbers.
        ValueError: If the selection is empty.
    """
    if not selected:
        raise ValueError(f"track selection for {owner} is empty")

    for number in selected:
        if number not in numbers:
            raise NotFoundError(f"no track {number!r} in {owner}{_listed(numbers)}")

    return sum(1 << number for number in set(selected))


def _listed(numbers: Sequence[int]) -> str:
    if not numbers:
        return ""

    if len(numbers) == 1:
        return f", only track {numbers[0]}"

    first, last = numbers[0], numbers[-1]
    if list(numbers) == list(range(first, last + 1)):
        return f", only tracks {first} to {last}"

    return f" (available tracks: {' '.join(map(str, numbers))})"


def track_audio(stream: Stream, selected: Collection[int]) -> Audio:
    """Select stored channels without copying their sample arrays."""
    audio = stream.audio
    indices = selected_channels(stream.tracks, selected)
    channels = [audio.channels[index] for index in indices]
    return Audio(channels, audio.sample_rate, audio.loop)
