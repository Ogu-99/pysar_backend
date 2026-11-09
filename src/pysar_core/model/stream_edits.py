"""Add stream sounds and replace their audio through archive history.

External stream edits remain in memory until saving. DS streams are stored inside the archive and require a stream
player with enough channels.
"""

from pysar_core.codec.audio import Audio
from pysar_core.convert.encoding import AudioSource, Loop, SampleFormat, audio_of, encode_file
from pysar_core.errors import EditError, NotFoundError
from pysar_core.filesystem import StrPath
from pysar_core.formats import FileKind
from pysar_core.model.archive import SoundArchive
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.edit_checks import check_references_to, contains
from pysar_core.model.external_files import ExternalFiles, external_files, writable_parts
from pysar_core.model.files import Serialized, SoundFile
from pysar_core.model.items import StreamFileType, StreamSound, describe
from pysar_core.model.limits import make_room
from pysar_core.model.players import fitting_player
from pysar_core.model.stream_info import update_stream_info
from pysar_core.platform import Family
from pysar_core.quality import Quality
from pysar_core.sounds import sound_formats
from pysar_core.versions import Version

STREAM_FOLDER = "stream"


def add_stream_sound(
    archive: SoundArchive,
    sound: StreamSound,
    source: AudioSource,
    *,
    path: str | None = None,
    index: int | None = None,
    loop: Loop = True,
    sample_format: SampleFormat | int | None = None,
    quality: Quality = Quality.CONSOLE,
) -> None:
    """Add a stream sound and a newly encoded file as one undoable edit.

    Args:
        path: Archive-relative path. None derives it from the sound name. DS streams have no external path.
        index: Sound-list insertion position. None appends.
        loop: Loop selection passed to audio_of().
    """
    if sound.file is not None:
        raise EditError(f"cannot encode a new stream for {describe(sound)} because it already has a file")

    if archive.family is Family.NITRO:
        _add_stored_stream_sound(archive, sound, source, index, loop, sample_format, quality, path)
        return

    if path is None:
        if sound.name is None:
            raise EditError("an unnamed stream sound requires an external file path")

        extension = FileKind.STREAM.extension(archive.family)
        path = f"{STREAM_FOLDER}/{sound.name}{extension}"

    writable_parts(path)
    audio = audio_of(source, loop, quality)
    data = stream_file_data(archive, audio, sample_format, quality)
    with archive.history.edit(f"Add {describe(sound)}"):
        file = SoundFile(data, external_path=path)
        archive.add(file)
        archive.history.set(sound, "file", file)
        archive.add(sound, index)
        update_stream_info(archive, sound, data)
        make_room(archive, sound)


def _add_stored_stream_sound(
    archive: SoundArchive,
    sound: StreamSound,
    source: AudioSource,
    index: int | None,
    loop: Loop,
    sample_format: SampleFormat | int | None,
    quality: Quality,
    path: str | None,
) -> None:
    if path is not None:
        raise EditError(f"internal DS streams cannot use external path {path!r}")

    audio = audio_of(source, loop, quality)
    data = stream_file_data(archive, audio, sample_format, quality)
    formats = sound_formats(archive.family, archive.platform)
    channels = formats.stream_layout(data).channel_count
    with archive.history.edit(f"Add {describe(sound)}"):
        file = SoundFile(data)
        archive.add(file)
        archive.history.set(sound, "file", file)
        player = fitting_player(archive, StreamSound, sound.player, channels)
        archive.history.set(sound, "player", player)
        archive.add(sound, index)
        update_stream_info(archive, sound, data)
        make_room(archive, sound)


def use_stream_file(
    archive: SoundArchive, sound: StreamSound, path: str, *, directory: ExternalFiles | StrPath | None = None
) -> None:
    """Point a sound at an existing stream file and update its metadata.

    Unlisted sounds are appended to the archive. Newly referenced files retain their bytes for playback and saving.

    Args:
        path: File path relative to the archive directory.
        directory: File search locations. None uses the archive's locations.
    """
    file_search = external_files(directory) or archive.external_files
    found = file_search.find(path)
    if found is None:
        raise NotFoundError(f"stream file {path!r} was not found")

    data = found.read_bytes()
    with archive.history.edit(f"Let {describe(sound)} play {path}"):
        files = archive.files
        file = next((each for each in files if each.external_path == path), None)
        if file is None:
            file = stored_stream_file(archive, data, path)
            if capabilities_of(archive).stores(SoundFile, "external_size"):
                file.external_size = len(data)
            archive.add(file)
        elif file.is_empty:
            archive.replace_file_data(file, data)
        else:
            data = bytes(Serialized().data(file))

        archive.history.set(sound, "file", file)
        if archive.family is Family.NITRO:
            channels = sound_formats(archive.family, archive.platform).stream_layout(data).channel_count
            player = fitting_player(archive, StreamSound, sound.player, channels)
            archive.history.set(sound, "player", player)
        if not contains(archive.sounds, sound):
            archive.add(sound)

        update_stream_info(archive, sound, data)
        make_room(archive, sound)


def replace_stream_audio(
    archive: SoundArchive,
    sound: StreamSound,
    source: AudioSource,
    *,
    loop: Loop = True,
    sample_format: SampleFormat | int | None = None,
    quality: Quality = Quality.CONSOLE,
) -> None:
    """Replace audio for every stream sound sharing this file and update their playback metadata.

    Alto recordings keep their channel layout and update their BARS entries (game_audio.alto.editing).
    """
    check_references_to(archive, sound)
    if archive.family is Family.ALTO:
        from pysar_core.game_audio.alto.editing import replace_audio

        replace_audio(archive, sound, source, loop=loop, sample_format=sample_format, quality=quality)
        return

    file = sound.file
    if file is None or (file.is_empty and not file.is_external):
        raise EditError(f"cannot replace audio for {describe(sound)} without a stream file")

    if sound.file_type is not StreamFileType.STREAM:
        raise EditError(f"cannot replace audio for {describe(sound)} with file type {sound.file_type.name!r}")

    audio = audio_of(source, loop, quality)
    data = stream_file_data(archive, audio, sample_format, quality)
    formats = sound_formats(archive.family, archive.platform)
    channels = formats.stream_layout(data).channel_count
    with archive.history.edit(f"Replace the audio of {describe(sound)}"):
        archive.replace_file_data(file, data)
        for other in archive.users(file):
            if isinstance(other, StreamSound):
                update_stream_info(archive, other, data)
                player = fitting_player(archive, StreamSound, other.player, channels)
                archive.set(other, player=player)


def stream_file_data(
    archive: SoundArchive, audio: Audio, sample_format: SampleFormat | int | None, quality: Quality = Quality.CONSOLE
) -> bytes:
    """Encode a stream using the archive target and its stream version."""
    version: Version | None = None
    if archive.family is Family.NW4R:
        version = archive.target.version(FileKind.STREAM)

    return encode_file(
        audio, FileKind.STREAM, archive.target, sample_format=sample_format, version=version, quality=quality
    )


def stored_stream_file(archive: SoundArchive, data: bytes, path: str) -> SoundFile:
    """Create an internal DS stream or an external stream held in memory until saving."""
    if archive.family is Family.NITRO:
        return SoundFile(data)

    return SoundFile(data, external_path=path)
