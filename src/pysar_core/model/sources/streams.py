"""Resolve stream audio and archive-level playback metadata.

stream_of() decodes audio. stream_tracks() and stream_timing() read metadata without decoding samples.
Newer 3DS archives can override a stream file's track settings. Unsupported AAC resources raise RenderError.
"""

from typing import TYPE_CHECKING, Any

from pysar_core.errors import FormatError, RenderError
from pysar_core.filesystem import StrPath
from pysar_core.formats import FileKind
from pysar_core.formats.detection import detect
from pysar_core.formats.support import format_of
from pysar_core.model.external_files import ExternalFiles
from pysar_core.model.families import played_value
from pysar_core.model.items import StreamFileType, StreamSound, describe
from pysar_core.sounds import SoundFormats, Stream, StreamTiming, StreamTrack, sound_formats

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

from .files import _contents, file_data


def stream_of(archive: "SoundArchive", sound: StreamSound, directory: ExternalFiles | StrPath | None) -> Stream:
    """Decode a stream and apply track settings stored by the archive.

    Args:
        directory: Explicit companion search root. None uses the archive's retained search folders.
    """
    contents, formats = _stream_file(archive, sound, directory)
    stream = formats.stream_of(contents)
    if sound.tracks is None:
        return stream

    return Stream(stream.audio, _archive_tracks(archive, sound))


def stream_tracks(
    archive: "SoundArchive", sound: StreamSound, directory: ExternalFiles | StrPath | None
) -> list[StreamTrack]:
    """Read track metadata without decoding audio. Archive overrides take precedence over file tracks."""
    if sound.tracks is not None:
        return _archive_tracks(archive, sound)

    contents, formats = _stream_file(archive, sound, directory)
    return formats.stream_tracks(contents)


def _archive_tracks(archive: "SoundArchive", sound: StreamSound) -> list[StreamTrack]:

    return [
        StreamTrack(
            tuple(track.channels),
            volume=track.volume,
            pan=track.pan,
            lpf_freq=played_value(archive, track, "lpf_freq"),
            biquad_type=played_value(archive, track, "biquad_type"),
            biquad_value=played_value(archive, track, "biquad_value"),
            main_send=played_value(archive, track, "main_send"),
        )
        for track in sound.tracks or []
    ]


def stream_timing(
    archive: "SoundArchive", sound: StreamSound, directory: ExternalFiles | StrPath | None
) -> StreamTiming:
    """Read sample timing and loop metadata without decoding audio."""
    contents, formats = _stream_file(archive, sound, directory)
    return formats.stream_timing(contents)


def _stream_file(
    archive: "SoundArchive", sound: StreamSound, directory: ExternalFiles | StrPath | None
) -> tuple[Any, SoundFormats]:
    if sound.file_type is not StreamFileType.STREAM:
        raise RenderError(f"cannot decode {sound.file_type.name!r} audio for {describe(sound)}")

    file = sound.file
    if file is None or file.external_path is None:
        return _contents(archive, file, {FileKind.STREAM}, sound)

    data = file_data(archive, sound, directory)
    try:
        detected = detect(data)
    except FormatError:
        detected = None

    if detected is None or detected.kind is not FileKind.STREAM:
        stored = file.external_path
        raise RenderError(f"cannot play {describe(sound)}: file {stored!r} is not a stream")

    stream = format_of(detected.family, detected.platform, detected.kind).read(data)
    return stream, sound_formats(detected.family, detected.platform)
