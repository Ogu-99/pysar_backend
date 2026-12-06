"""Add stream sounds and replace their audio through archive history.

External stream edits remain in memory until saving. DS streams are stored inside the archive and require a stream
player with enough channels. A Switch stream sound of file type Opus gets new Opus audio, unless a sample format asks
for a stream file instead.
"""

from collections.abc import Sequence

from pysar_core.codec.audio import Audio
from pysar_core.codec.resampling import resampled
from pysar_core.convert.encoding import AudioSource, Loop, SampleFormat, audio_of, encode_file
from pysar_core.errors import EditError, NotFoundError
from pysar_core.filesystem import StrPath
from pysar_core.formats import FileKind, nxopus
from pysar_core.model.archive import SoundArchive
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.edit_checks import check_references_to, contains
from pysar_core.model.external_files import ExternalFiles, external_files, writable_parts
from pysar_core.model.files import Serialized, SoundFile
from pysar_core.model.items import StreamFileType, StreamSound, describe
from pysar_core.model.limits import make_room
from pysar_core.model.players import fitting_player
from pysar_core.model.stream_info import update_stream_info
from pysar_core.model.stream_regions import KeptRegions, RegionsKept, kept_regions, kept_version, regions_file
from pysar_core.platform import Family
from pysar_core.quality import Quality
from pysar_core.sounds import sound_formats
from pysar_core.versions import Version

STREAM_FOLDER = "stream"
# Opus audio of each channel takes this many bits a second, like Alto recordings of the Switch get
OPUS_BITRATE = 80000
OPUS_CHANNELS = 2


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
    regions: KeptRegions | Sequence[tuple[int, int]] = KeptRegions.AUTO,
) -> RegionsKept | None:
    """Replace audio for every stream sound sharing this file and update their playback metadata.

    Alto recordings keep their channel layout and update their BARS entries (game_audio.alto.editing). Opus stream
    sounds get an Opus file at 48 kHz when sample_format is None.

    Args:
        regions: What happens to the old file's regions (model.stream_regions.kept_regions()). Explicit (start, end)
            sample ranges replace them.

    Returns:
        What the new file kept of the old regions. None when there were none to keep.
    """
    check_references_to(archive, sound)
    if archive.family is Family.ALTO:
        from pysar_core.game_audio.alto.editing import replace_audio

        replace_audio(archive, sound, source, loop=loop, sample_format=sample_format, quality=quality)
        return None

    audio = audio_of(source, loop, quality)
    if sound.file_type is StreamFileType.OPUS and sample_format is None:
        replace_opus_audio(archive, sound, audio)
        return None

    if sound.file_type is not StreamFileType.STREAM:
        # Nothing here encodes AAC
        give_stream_file(archive, sound, stream_file_data(archive, audio, sample_format, quality))
        return None

    _check_replaceable(sound)
    old = regions_file(archive, sound)
    version = None if old is None else kept_version(old)
    data = stream_file_data(archive, audio, sample_format, quality, version=version)
    kept = None
    if old is not None or not isinstance(regions, KeptRegions):
        data, kept = kept_regions(old or data, data, regions)
    replace_stream_data(archive, sound, data)
    return kept


def give_stream_file(archive: SoundArchive, sound: StreamSound, data: bytes) -> None:
    """Let an AAC or Opus stream sound play a stream file of its own, as one undoable edit.

    The stream file is of the archive's own format. Sounds sharing the AAC or Opus file keep it.
    """
    with archive.history.edit(f"Replace the audio of {describe(sound)}"):
        # The loop of an AAC or Opus file is the archive's. A stream file keeps its own.
        archive.set(sound, file_type=StreamFileType.STREAM, loop=None, end=None, decode_mode=0)
        replace_stream_data(archive, sound, data, own=True)


def replace_opus_audio(archive: SoundArchive, sound: StreamSound, audio: Audio) -> None:
    """Encode audio as the Opus file of an Opus stream sound and every sound sharing it, as one undoable edit.

    The archive gives where the file ends and loops, so each sound sharing it gets the new end and loop.

    Raises:
        EditError: If the audio has more than two channels or no samples.
    """
    file = sound.file
    if file is None or (file.is_empty and not file.is_external):
        raise EditError(f"cannot replace audio for {describe(sound)} without an Opus file")

    audio, data = opus_file(audio)
    with archive.history.edit(f"Replace the audio of {describe(sound)}"):
        archive.replace_file_data(file, data)
        for user in archive.users(file):
            if isinstance(user, StreamSound) and user.file_type is StreamFileType.OPUS:
                archive.set(user, end=audio.sample_count, loop=audio.loop, channel_count=audio.channel_count)
                if user.prefetch is not None:
                    archive.set(user, prefetch=None)

        if file.is_external and capabilities_of(archive).stores(SoundFile, "external_size"):
            archive.set(file, external_size=len(data))


def opus_file(audio: Audio) -> tuple[Audio, bytes]:
    """Encode audio as a Switch Opus file.

    Returns:
        The audio as the file stores it, and the file's bytes. The stored
        audio is at 48 kHz and ends at its loop end.

    Raises:
        EditError: If the audio has more than two channels or no samples.
    """
    if audio.channel_count > OPUS_CHANNELS:
        raise EditError(f"Opus files hold one or two channels, the audio has {audio.channel_count}")

    audio = resampled(audio, nxopus.RATE)
    if audio.loop is not None:
        end = audio.loop[1]
        audio = Audio([channel[:end] for channel in audio.channels], audio.sample_rate, audio.loop)

    if not audio.sample_count:
        raise EditError("cannot encode audio of 0 samples as an Opus file")

    return audio, nxopus.encode(audio, bitrate=OPUS_BITRATE * audio.channel_count)


def replace_stream_data(archive: SoundArchive, sound: StreamSound, data: bytes, *, own: bool = False) -> None:
    """Let a stream sound play an encoded stream file as one undoable edit.

    The data replaces the sound's file for every sound sharing it. Alto recordings aren't stream files and are refused.

    Args:
        own: Give the sound a new file at own_stream_path() instead. The sounds sharing its old file keep it.
    """
    check_references_to(archive, sound)
    if archive.family is Family.ALTO:
        raise EditError(f"cannot replace the recording of {describe(sound)} with stream file data")

    _check_replaceable(sound)
    formats = sound_formats(archive.family, archive.platform)
    channels = formats.stream_layout(data).channel_count
    with archive.history.edit(f"Replace the audio of {describe(sound)}"):
        if own:
            path = own_stream_path(archive, sound)
            file = SoundFile(data) if path is None else stored_stream_file(archive, data, path)
            archive.add(file)
            archive.set(sound, file=file)
            users = [sound]
        else:
            current = sound.file
            assert current is not None
            archive.replace_file_data(current, data)
            users = [other for other in archive.users(current) if isinstance(other, StreamSound)]
        for other in users:
            update_stream_info(archive, other, data)
            player = fitting_player(archive, StreamSound, other.player, channels)
            archive.set(other, player=player)


def own_stream_path(archive: SoundArchive, sound: StreamSound) -> str | None:
    """Return a free path for a stream file of the sound's own, None where streams are stored in the archive.

    The file goes next to the sound's current one and is named after the sound, like strm/STRM_SONG.brstm. A number
    follows the name when that path is taken.
    """
    if archive.family is Family.NITRO:
        return None

    if sound.name is None:
        raise EditError(f"an unnamed stream sound requires an external file path, {describe(sound)} has none")

    current = sound.file.external_path if sound.file is not None else None
    folder = current.replace("\\", "/").rpartition("/")[0] if current else STREAM_FOLDER
    extension = FileKind.STREAM.extension(archive.family)
    taken = {file.external_path.lower() for file in archive.files if file.external_path is not None}
    stem = f"{folder}/{sound.name}" if folder else sound.name
    path = f"{stem}{extension}"
    number = 2
    while path.lower() in taken or archive.external_files.find(path) is not None:
        path = f"{stem}_{number}{extension}"
        number += 1

    writable_parts(path)
    return path


def _check_replaceable(sound: StreamSound) -> None:
    file = sound.file
    if file is None or (file.is_empty and not file.is_external):
        raise EditError(f"cannot replace audio for {describe(sound)} without a stream file")

    if sound.file_type is not StreamFileType.STREAM:
        raise EditError(f"cannot replace audio for {describe(sound)} with file type {sound.file_type.name!r}")


def stream_file_data(
    archive: SoundArchive,
    audio: Audio,
    sample_format: SampleFormat | int | None,
    quality: Quality = Quality.CONSOLE,
    *,
    version: Version | None = None,
) -> bytes:
    """Encode a stream using the archive target and its stream version, or another version given."""
    if version is None and archive.family is Family.NW4R:
        version = archive.target.version(FileKind.STREAM)

    return encode_file(
        audio, FileKind.STREAM, archive.target, sample_format=sample_format, version=version, quality=quality
    )


def stored_stream_file(archive: SoundArchive, data: bytes, path: str) -> SoundFile:
    """Create an internal DS stream or an external stream held in memory until saving."""
    if archive.family is Family.NITRO:
        return SoundFile(data)

    return SoundFile(data, external_path=path)
