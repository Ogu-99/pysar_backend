"""Update stream-sound metadata from encoded stream data.

Channel counts and track settings follow the fields supported by the archive version. Existing compatible tracks
are retained when the stream format does not define tracks.
"""

from typing import Any

from pysar_core.errors import EditError
from pysar_core.formats.support import platform_named
from pysar_core.model.archive import SoundArchive
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.families import stores
from pysar_core.model.files import SoundFile
from pysar_core.model.items import StreamFileType, StreamSound, StreamSoundTrack, describe, stereo_tracks
from pysar_core.platform import is_file_compatible
from pysar_core.sounds import sound_formats


def update_stream_info(archive: SoundArchive, sound: StreamSound, stream: bytes) -> None:
    """Update stored channel and track metadata in one history edit.

    Fields omitted by the archive version remain unchanged. Streams without track records retain compatible sound tracks
    or receive stereo pairs. The sound loses its prefetch file, which was made from the stream it played before.
    """
    file = sound.file
    if file is None:
        raise EditError(f"cannot update stream metadata for {describe(sound)} without a file")

    if sound.file_type is not StreamFileType.STREAM:
        raise EditError(f"cannot read stream metadata for {describe(sound)} with file type {sound.file_type.name!r}")

    sound_values = _stream_values(archive, sound, stream)
    with archive.history.edit("Update stream info"):
        archive.set(sound, **_stored(archive, StreamSound, sound_values))
        # A prefetch file copies the start of its stream. The game would play the old start and then read the new
        # stream with the old layout. Without a prefetch it streams the whole file.
        if sound.prefetch is not None:
            archive.set(sound, prefetch=None)

        if file.is_external:
            file_values = {"external_size": len(stream)}
            archive.set(file, **_stored(archive, SoundFile, file_values))


def _stream_values(archive: SoundArchive, sound: StreamSound, stream: bytes) -> dict[str, Any]:
    layout = sound_formats(archive.family, archive.platform).stream_layout(stream)
    if not is_file_compatible(
        layout.family, layout.platform, target_family=archive.family, target_platform=archive.platform
    ):
        platform = platform_named(layout.family, layout.platform)
        expected = platform_named(archive.family, archive.platform)
        raise EditError(f"stream platform must be {expected!r}, got {platform!r}")

    channel_count = layout.channel_count
    if not channel_count:
        raise EditError("cannot play a stream with no channels")

    if layout.tracks is not None:
        tracks = [
            StreamSoundTrack(
                list(track.channels),
                volume=track.volume,
                pan=track.pan,
                surround_pan=track.surround_pan,
                surround_mode=track.surround_mode,
            )
            for track in layout.tracks
        ]
    elif sound.tracks and all(
        track.channels and all(0 <= index < channel_count for index in track.channels) for track in sound.tracks
    ):
        tracks = sound.tracks
    else:
        tracks = stereo_tracks(channel_count)

    if not tracks:
        raise EditError("cannot play a stream with no tracks")

    capabilities = capabilities_of(archive)
    played = min(len(tracks), capabilities.stream_tracks)
    return {
        "channel_count": min(channel_count, capabilities.stream_channels),
        "track_flags": (1 << played) - 1,
        "tracks": tracks,
    }


def _stored(archive: SoundArchive, kind: type, values: dict[str, Any]) -> dict[str, Any]:
    return {name: value for name, value in values.items() if stores(archive, kind, name)}
