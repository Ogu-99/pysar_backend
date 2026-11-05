"""Adapt standalone audio sources to the stream playback interface.

stream_of() decodes streams or wraps waves as one track containing every channel. Wave archives require an entry
index. Archive sound resolution belongs to model.sources.
"""

from pysar_core.codec.audio import Audio
from pysar_core.errors import ArgumentError, NotFoundError, UnsupportedError
from pysar_core.formats import FileKind
from pysar_core.model.loose_files import LooseFile
from pysar_core.model.sources import SoundSelector
from pysar_core.sounds import Stream, StreamTrack, sound_formats

PLAYABLE_FILES = (FileKind.STREAM, FileKind.WAVE, FileKind.WAVE_ARCHIVE)


def wave_index(source: LooseFile | Audio, name: SoundSelector | None) -> int | None:
    if isinstance(source, LooseFile) and source.kind is FileKind.WAVE_ARCHIVE:
        if not isinstance(name, int):
            raise ArgumentError(f"expected a wave-archive index, got {name!r}")

        return name

    if name is None:
        return None

    if isinstance(source, Audio):
        raise ArgumentError(f"decoded audio takes no sound selector, got {name!r}")

    raise ArgumentError(f"standalone {source.magic!r} file takes no sound selector, got {name!r}")


def stream_of(source: LooseFile | Audio, name: SoundSelector | None = None) -> Stream:
    """Decode a standalone source into stream audio and track metadata.

    Args:
        name: Required wave-archive index. Other sources accept only None.
    """
    if isinstance(source, LooseFile) and source.kind not in PLAYABLE_FILES:
        raise UnsupportedError(f"cannot play {source.magic!r} without an archive sound")

    index = wave_index(source, name)
    if isinstance(source, Audio):
        return _wave_stream(source)

    formats = sound_formats(source.family, source.platform)
    if index is not None:
        waves = formats.archive_waves(source.contents)
        if not 0 <= index < len(waves):
            raise NotFoundError(f"wave index {index!r} is outside the archive range 0 <= index < {len(waves)}")

        return _wave_stream(waves.audio(index))

    if source.kind is FileKind.STREAM:
        return formats.stream_of(source.contents)

    return _wave_stream(formats.wave_audio(source.contents))


def _wave_stream(audio: Audio) -> Stream:
    return Stream(audio, [StreamTrack(tuple(range(audio.channel_count)))])
