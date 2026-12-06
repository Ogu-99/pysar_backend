"""Open one standalone sound file as an archive of its own.

file_archive() puts a stream, wave, sequence or bank file in an in-memory archive holding its one sound or bank. The
archive's tools then work on the file: playback, Replace audio, region edits, undo and pasting into other archives.
FileArchive.save() writes the file back in its own format, not as an archive. FileArchive.converted() encodes a stream
or wave in another console's format. new_stream_file() and new_wave_file() make a file from audio.

A bank or wave-sound file takes the wave archive of the same name beside it, like BANK.bcbnk and BANK.bcwar. Saving
writes that wave archive back when it changed. Wii wave archives belong to a bank, so they open only with one.

    >>> archive = file_archive("song.bfstm")
    >>> archive.sounds[0].render()
"""

import re
from pathlib import Path
from typing import TypeVar

from pysar_core.binary import Buffer
from pysar_core.codec import aac
from pysar_core.codec.audio import Audio
from pysar_core.convert.encoding import AudioSource, Loop, SampleFormat, audio_of, encode_audio
from pysar_core.errors import EditError, NotFoundError, UnsupportedError
from pysar_core.exporting.files import AAC_EXTENSION, OPUS_EXTENSION
from pysar_core.filesystem import FileSource, StrPath, read_file, save_file
from pysar_core.formats import FileKind, nxopus
from pysar_core.formats.detection import detect
from pysar_core.formats.support import Target
from pysar_core.handles.archive import Archive
from pysar_core.handles.assembling import PLAYED_AT_ONCE, PLAYER_NAME, archive_of
from pysar_core.importing import read_audio_file
from pysar_core.model import sources, wave_contents
from pysar_core.model.archive import SoundArchive
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.files import SoundFile, WaveArchive
from pysar_core.model.items import Player, StreamFileType, StreamSound, WaveSound, stereo_tracks
from pysar_core.model.loose_files import LooseFile
from pysar_core.model.new_files import new_wave_archive, new_wave_sound_data
from pysar_core.model.stream_edits import STREAM_FOLDER, opus_file
from pysar_core.model.stream_info import update_stream_info
from pysar_core.model.wave_sound_edits import single_note_entry
from pysar_core.opening import open_data
from pysar_core.platform import Family, Platform
from pysar_core.quality import Quality
from pysar_core.sounds import alto

# The kinds file_archive() opens
KINDS = (FileKind.STREAM, FileKind.WAVE, FileKind.SEQUENCE, FileKind.BANK, FileKind.WAVE_SOUND, FileKind.WAVE_ARCHIVE)
# Names start the way the file's kind does in Nintendo's tools when the file name starts with a digit
_NAME_PREFIXES = {
    FileKind.STREAM: "STRM",
    FileKind.WAVE: "WAVE",
    FileKind.SEQUENCE: "SEQ",
    FileKind.BANK: "BANK",
    FileKind.WAVE_SOUND: "WSD",
    FileKind.WAVE_ARCHIVE: "WARC",
}
_NOT_NAME = re.compile(r"[^A-Za-z0-9_]+")
S = TypeVar("S", StreamSound, WaveSound)


class FileArchive(Archive):
    """An archive made of one standalone sound file. Saving writes that file in its own format.

    Attributes:
        kind: The kind of the file. A stream stays a stream when an AAC file's audio is replaced by a stream file.
        companion: The wave archive file beside a bank or wave-sound file that its waves came from. None without one.
    """

    def __init__(self, model: SoundArchive, kind: FileKind, companion: Path | None = None) -> None:
        super().__init__(model)
        self.kind = kind
        self.companion = companion
        # The companion's bytes as last read or written. Saving skips it while they're the same.
        self._companion_saved = self._companion_data()

    def __repr__(self) -> str:
        where = "in memory" if self.path is None else self.path.name
        return f"<FileArchive {where}, {self.platform.value}>"

    @property
    def extension(self) -> str:
        """The extension the file has now, like ".bfstm". An AAC file keeps ".aac" until its audio is replaced.

        A Nintendo Opus file keeps ".opus" while it stays one.
        """
        file_type = _stream(self.model).file_type if self.kind is FileKind.STREAM else None
        if file_type is StreamFileType.AAC:
            return AAC_EXTENSION

        if file_type is StreamFileType.OPUS:
            return OPUS_EXTENSION

        return self.kind.extension(self.family)

    def to_bytes(self) -> bytes:
        """Serialize the file as it is now, with any edits."""
        model = self.model
        if self.kind is FileKind.STREAM:
            return _file(_stream(model)).data

        if self.kind is FileKind.WAVE and model.family is Family.NITRO:
            return wave_contents.wave(model, model.wave_archives[0], 0)

        if self.kind is FileKind.WAVE:
            wave_archive, index = sources.wave_of(model, _sound(model, WaveSound))
            return wave_contents.wave(model, wave_archive, index)

        if self.kind is FileKind.SEQUENCE:
            return _file(model.sounds[0] if model.sounds else None).data

        if self.kind is FileKind.BANK:
            return _file(model.banks[0] if model.banks else None).data

        if self.kind is FileKind.WAVE_ARCHIVE:
            return model.wave_archives[0].data

        return model.files[0].data

    def audio(self) -> Audio:
        """Decode a stream or wave file with its loop: every channel at the file's own sample rate.

        Raises:
            UnsupportedError: If the file is another kind, like a sequence.
        """
        if self.kind is FileKind.STREAM:
            return sources.stream_of(self.model, _stream(self.model), None).audio

        if self.kind is FileKind.WAVE:
            return read_audio_file(self.to_bytes()).audio

        raise UnsupportedError(f"cannot decode a standalone {self.kind.name.lower()!r} file as audio")

    def converted(
        self,
        extension: str,
        *,
        sample_format: SampleFormat | int | None = None,
        quality: Quality = Quality.CONSOLE,
        platform: Platform | None = None,
    ) -> bytes:
        """Encode the file's audio() as a stream or wave file of another format, like a BFSTM file as a BRSTM file.

        Unlike exporting a sound, nothing is mixed or resampled. The channels, the sample rate and the loop stay.

        Args:
            extension: Any extension encode_audio() takes, like ".brstm".
            platform: The console of an extension two share, like the Switch for a little-endian ".bfstm". None takes
                the first, the Wii U for ".bfstm".

        Raises:
            UnsupportedError: If the file isn't a stream or wave file, or the extension names no format Pysar encodes.
        """
        target = None if platform is None else Target(platform)
        return encode_audio(self.audio(), extension, sample_format, quality=quality, target=target)

    def save(self, path: StrPath | None = None) -> None:
        """Write the file to path, or to where it was opened or last saved.

        A bank or wave-sound file also writes its companion wave archive when it changed. A save to another folder
        writes the wave archive beside the new file.

        Raises:
            EditError: If an edit is active, or path is None for a file that was never saved.
        """
        model = self.model
        if model.history.editing:
            raise EditError("cannot save during an active archive edit")

        destination = Path(path) if path is not None else model.path
        if destination is None:
            raise EditError("file has no destination path. Pass a path to save()")

        save_file(destination, self.to_bytes())
        waves = self._companion_data()
        if waves is not None and self.companion is not None:
            companion = destination.with_suffix(self.companion.suffix)
            if companion != self.companion or waves != self._companion_saved:
                save_file(companion, waves)
            self.companion, self._companion_saved = companion, waves

        model.path = destination
        model.history.mark_saved()

    def _companion_data(self) -> bytes | None:
        if self.companion is None:
            return None

        holder = self.model.banks[0].file if self.kind is FileKind.BANK else self.model.files[0]
        if holder is not None and holder.wave_archive is not None:
            return holder.wave_archive.data

        return self.model.wave_archives[0].data if self.model.wave_archives else None


def file_archive(source: LooseFile | FileSource, *, data: Buffer | None = None) -> FileArchive:
    """Open a standalone sound file as an archive holding its one sound, bank or wave archive.

    Args:
        source: An opened file or its path. A path names the file even when data is given.
        data: The file's bytes, read from source when None. Keep them unchanged while the archive is in use.

    Raises:
        UnsupportedError: If the file isn't one of KINDS, or is a Wii wave archive without its bank.
        FormatError: If the file is damaged or no sound file.
    """
    loose = _loose(source, data)
    kind = loose.kind
    if kind not in KINDS:
        raise UnsupportedError(f"cannot open a standalone {loose.magic!r} file as an archive")

    if kind in (FileKind.SEQUENCE, FileKind.BANK, FileKind.WAVE_SOUND):
        return _assembled(loose)

    model = SoundArchive(_target(loose))
    model.path = loose.path
    model.players.append(Player(PLAYER_NAME, PLAYED_AT_ONCE))
    name = _name(loose)
    if kind is FileKind.STREAM:
        _add_stream(model, loose, name)
    elif kind is FileKind.WAVE:
        _add_wave(model, loose, name)
    else:
        _add_wave_archive(model, loose, name)

    _built(model)
    return FileArchive(model, kind)


def new_stream_file(
    source: AudioSource,
    extension: str,
    *,
    name: str | None = None,
    loop: Loop = True,
    sample_format: SampleFormat | int | None = None,
    quality: Quality = Quality.CONSOLE,
    platform: Platform | None = None,
    opus: bool = False,
) -> FileArchive:
    """Encode audio as a stream file and open it as an unsaved archive without a path.

    Args:
        extension: The stream format, like ".bfstm". Any stream extension
            encode_audio() takes, or ".opus" for a Switch Opus file.
        name: The file name the stream sound is named after, like "song.bfstm". None names it STRM.
        loop: Loop selection passed to audio_of().
        platform: The console of an extension two share, like the Switch for ".bfstm". None takes the first.
        opus: Encode a ".bwav" recording as Opus. sample_format doesn't
            count then.

    Raises:
        UnsupportedError: If extension names no stream format, or opus is
            asked of a format other than ".bwav".
        EditError: If an Opus file would get more than two channels.
    """
    audio = audio_of(source, loop, quality)
    if extension.lower() == OPUS_EXTENSION:
        data = opus_file(audio)[1]
    elif opus:
        if extension.lower() != FileKind.STREAM.extension(Family.ALTO):
            raise UnsupportedError(f"only BWAV recordings and Opus files hold Opus, got extension {extension!r}")

        data = alto.encode_opus(audio)
    else:
        target = None if platform is None else Target(platform)
        data = encode_audio(audio, extension, sample_format, quality=quality, target=target)

    return _new_file(data, FileKind.STREAM, extension, name)


def new_wave_file(
    source: AudioSource,
    extension: str,
    *,
    name: str | None = None,
    loop: Loop = True,
    sample_format: SampleFormat | int | None = None,
    quality: Quality = Quality.CONSOLE,
    platform: Platform | None = None,
) -> FileArchive:
    """Encode audio as a wave file and open it as an unsaved archive without a path.

    Args:
        extension: The wave format, like ".bfwav". Any wave extension
            encode_audio() takes.
        name: The file name the wave is named after, like "jump.bfwav".
            None names it WAVE.
        loop: Loop selection passed to audio_of().
        platform: The console of an extension two share, like the Switch
            for ".bfwav". None takes the first.

    Raises:
        UnsupportedError: If extension names no wave format.
    """
    target = None if platform is None else Target(platform)
    data = encode_audio(audio_of(source, loop, quality), extension, sample_format, quality=quality, target=target)

    return _new_file(data, FileKind.WAVE, extension, name)


def _new_file(data: bytes, kind: FileKind, extension: str, name: str | None) -> FileArchive:
    loose = open_data(data)
    if not isinstance(loose, LooseFile) or loose.kind is not kind:
        raise UnsupportedError(f"expected a {kind.name.lower()} extension, got {extension!r}")

    loose.path = None if name is None else Path(name)
    archive = file_archive(loose)
    archive.model.path = None
    archive.model.history.mark_unsaved()
    return archive


def _loose(source: LooseFile | FileSource, data: Buffer | None) -> LooseFile:
    if isinstance(source, LooseFile):
        return source

    path = source if isinstance(source, str | Path) else None
    if data is None:
        data, path = read_file(source)

    opened = open_data(data, Path(path) if path is not None else None)
    if not isinstance(opened, LooseFile):
        raise UnsupportedError("cannot open a sound archive as a standalone file")

    return opened


def _target(loose: LooseFile) -> Target:
    target = Target.newest(loose.platform, loose.family)
    if isinstance(loose.contents, aac.AdtsFile | nxopus.OpusFile):
        return target

    # Replaced audio is encoded in the file's own version
    version = detect(loose.to_bytes()).version
    return target if version is None else target.with_version(loose.kind, version)


def _add_stream(model: SoundArchive, loose: LooseFile, name: str) -> None:
    data = loose.to_bytes()
    adts = isinstance(loose.contents, aac.AdtsFile)
    opus = isinstance(loose.contents, nxopus.OpusFile)
    sound = StreamSound(name=name, file=None, player=model.players[0])
    if model.family is Family.NITRO:
        file = SoundFile(data)
    else:
        extension = AAC_EXTENSION if adts else OPUS_EXTENSION if opus else FileKind.STREAM.extension(model.family)
        file = SoundFile(data, external_path=f"{STREAM_FOLDER}/{name}{extension}")
        if capabilities_of(model).stores(SoundFile, "external_size"):
            file.external_size = len(data)

    model.files.append(file)
    sound.file = file
    model.sounds.append(sound)
    if adts:
        sound.file_type = StreamFileType.AAC
        sound.channel_count = aac.info(data).channel_count
    elif opus:
        stream = nxopus.read(data)
        sound.file_type = StreamFileType.OPUS
        sound.channel_count = stream.channels
        sound.end = nxopus.sample_count(stream)
        sound.loop = stream.loop
        sound.tracks = stereo_tracks(stream.channels)
    else:
        update_stream_info(model, sound, data)


def _add_wave(model: SoundArchive, loose: LooseFile, name: str) -> None:
    if model.family is Family.NITRO:
        # The DS has no wave sounds. A wave is part of a wave archive.
        _add_wave_archive(model, loose, name, wave=True)
        return

    sound = WaveSound(name=name, file=None, player=model.players[0])
    file = new_wave_sound_data(model)
    sound.file = file
    if file.wave_archive is not None:
        wave_archive = file.wave_archive
    else:
        wave_archive = new_wave_archive(model, name)

    wave = wave_contents.add_wave(model, wave_archive, loose.to_bytes())
    sound.index = wave_contents.add_wave_sound_entry(model, file, single_note_entry(model, file, wave_archive, wave))
    model.sounds.append(sound)


def _add_wave_archive(model: SoundArchive, loose: LooseFile, name: str, *, wave: bool = False) -> None:
    if not capabilities_of(model).wave_archive_items:
        raise UnsupportedError(f"cannot open a standalone {loose.magic!r} file without the bank that plays it")

    if wave:
        wave_contents.add_wave(model, new_wave_archive(model, name), loose.to_bytes())
    else:
        model.wave_archives.append(WaveArchive(loose.to_bytes(), name=name))


def _assembled(loose: LooseFile) -> FileArchive:
    """Assemble a sequence, bank or wave-sound file with the wave archive of the same name beside it, if any."""
    companion = _companion(loose) if loose.kind is not FileKind.SEQUENCE else None
    files: list[LooseFile] = [loose]
    if companion is not None:
        opened = _loose(companion, None)
        if (opened.kind, opened.family, opened.platform) != (FileKind.WAVE_ARCHIVE, loose.family, loose.platform):
            companion = None
        else:
            files.append(opened)

    model = archive_of(files).model
    model.path = loose.path
    if model.sounds:
        model.sounds[0].name = _name(loose)
    if model.banks:
        model.banks[0].name = _name(loose)
    _built(model)
    return FileArchive(model, loose.kind, companion)


def _built(model: SoundArchive) -> None:
    """Start the history of a newly built archive. Building it isn't an edit to undo, and it's what the file holds."""
    model.history.clear()
    model.history.mark_saved()


def _companion(loose: LooseFile) -> Path | None:
    if loose.path is None:
        return None

    try:
        extension = FileKind.WAVE_ARCHIVE.extension(loose.family)
    except ValueError:
        return None

    found = loose.path.with_suffix(extension)
    return found if found.is_file() else None


def _name(loose: LooseFile) -> str:
    """Name an item after the file name up to its first dot, like Redc_bgm_Circus for Redc_bgm_Circus.my.32.bfstm.

    Characters other than A-Z, 0-9 and _ become _.
    """
    stem = loose.path.name.split(".")[0] if loose.path is not None else ""
    name = _NOT_NAME.sub("_", stem).strip("_")
    prefix = _NAME_PREFIXES[loose.kind]
    if not name:
        return prefix

    return f"{prefix}_{name}" if name[0].isdigit() else name


def _stream(model: SoundArchive) -> StreamSound:
    return _sound(model, StreamSound)


def _sound(model: SoundArchive, kind: type[S]) -> S:
    sound = model.sounds[0] if model.sounds else None
    if not isinstance(sound, kind):
        raise NotFoundError("the file's sound isn't in the archive anymore")

    return sound


def _file(item: object) -> SoundFile:
    file = getattr(item, "file", None)
    if not isinstance(file, SoundFile):
        raise NotFoundError("the file isn't in the archive anymore")

    return file
