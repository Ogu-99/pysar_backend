"""Edit wave archives and address their waves by index.

WaveArchive.waves provides playback and replacement operations. Removing a wave shifts later indexes. Existing Wave
objects keep their index and can therefore refer to different data after removal. Both JAudio generations store waves
inside AW files and export individual waves as WAV.
"""

from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pysar_core import importing
from pysar_core.codec.audio import Audio
from pysar_core.convert.encoding import Loop, SampleFormat, audio_of
from pysar_core.errors import ArgumentError, FormatError, NotFoundError, UnsupportedError
from pysar_core.exporting import files as exports
from pysar_core.filesystem import FileSource, StrPath, read_file, save_file
from pysar_core.formats import Detected, FileKind
from pysar_core.formats.detection import detect
from pysar_core.formats.support import platform_named
from pysar_core.formats.wav import write_wav
from pysar_core.handles.items import ArchiveFile, Item
from pysar_core.handles.wrapping import Setting, handles, register
from pysar_core.model import cleanup, jaudio_waves, wave_contents
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.files import WaveArchive as WaveArchiveData
from pysar_core.model.stored_waves import wave_audio
from pysar_core.model.wave_sound_edits import wave_for
from pysar_core.platform import is_file_compatible
from pysar_core.playback import playing
from pysar_core.playback.speakers import PlayingSound
from pysar_core.quality import Quality

if TYPE_CHECKING:
    from pysar_core.handles.archive import Archive


WaveSource = Audio | FileSource
WAV_EXTENSION = ".wav"


class WaveArchive(Item[WaveArchiveData]):
    __slots__ = ()
    name = Setting[str | None]()
    load_individually = Setting[bool]()
    external_path = Setting[str | None]()
    external_size = Setting[int]()

    @property
    def declared(self) -> Detected | None:
        """Return archive-provided metadata for a wave archive without its own header."""
        return self.item.declared

    @property
    def waves(self) -> "Waves":
        return Waves(self.archive, self.item)

    @property
    def played(self) -> set[int]:
        _, played = wave_contents.wave_usage(self.archive.model, self.item)
        return played

    @property
    def files(self) -> tuple[ArchiveFile, ...]:
        return handles(self.archive, wave_contents.files_using(self.archive.model, self.item))

    def required_wave_count(self) -> int:
        """Return the minimum wave count needed to satisfy existing references."""
        return wave_contents.required_wave_count(self.archive.model, self.item)

    def import_file(
        self,
        source: StrPath,
        *,
        loop: Loop = True,
        sample_format: SampleFormat | int | None = None,
        quality: Quality = Quality.CONSOLE,
    ) -> list[str]:
        return importing.import_file(
            self.archive.model, self.item, source, loop=loop, sample_format=sample_format, quality=quality
        )


class Waves:
    def __init__(self, archive: "Archive", wave_archive: WaveArchiveData) -> None:
        self.archive = archive
        self.wave_archive = wave_archive

    def __len__(self) -> int:
        return wave_contents.wave_count(self.archive.model, self.wave_archive)

    def __getitem__(self, index: int) -> "Wave":
        count = len(self)
        if not -count <= index < count:
            raise NotFoundError(f"no wave at index {index!r}, wave archive has {count} waves")

        return Wave(self.archive, self.wave_archive, index % count)

    def __iter__(self) -> Iterator["Wave"]:
        for index in range(len(self)):
            yield Wave(self.archive, self.wave_archive, index)

    def add(
        self,
        source: WaveSource,
        *,
        loop: Loop = True,
        sample_format: SampleFormat | int | None = None,
        quality: Quality = Quality.CONSOLE,
    ) -> "Wave":
        """Append a wave and return its index-based handle."""
        archive, wave_archive = self.archive, self.wave_archive
        if not _has_wave_files(archive):
            index = jaudio_waves.add_wave(
                archive.model,
                wave_archive,
                _audio_source(source),
                loop=loop,
                sample_format=sample_format,
                quality=quality,
            )
            return Wave(archive, wave_archive, index)

        wave = wave_file(archive, wave_archive, source, loop, sample_format, quality)
        index = wave_contents.add_wave(archive.model, wave_archive, wave)
        return Wave(archive, wave_archive, index)

    def __repr__(self) -> str:
        return f"<Waves of {self.wave_archive!r}, {len(self)}>"


class Wave:
    def __init__(self, archive: "Archive", wave_archive: WaveArchiveData, index: int) -> None:
        self.archive = archive
        self.wave_archive = wave_archive
        self.index = index

    @property
    def data(self) -> bytes:
        """Return a standalone native wave file.

        Raises:
            UnsupportedError: If this archive stores samples in JAudio AW files.
        """
        return wave_contents.wave(self.archive.model, self.wave_archive, self.index)

    @property
    def users(self) -> tuple[Any, ...]:
        model = self.archive.model
        users = wave_contents.wave_users(model, self.wave_archive, self.index)
        return handles(self.archive, users)

    def audio(self) -> Audio:
        return wave_audio(self.archive.model, self.wave_archive, self.index)

    def play(self) -> PlayingSound:
        if _has_wave_files(self.archive):
            return playing.play(self.data)

        return playing.play(self.audio())

    def export(self, to: StrPath) -> list[Path]:
        """Export this wave using the destination extension.

        JAudio AW samples support only WAV output. Loop points are preserved.
        """
        if _has_wave_files(self.archive):
            return exports.export(self.data, to=to)

        path = Path(to)
        if path.suffix.lower() != WAV_EXTENSION:
            raise UnsupportedError(f"jaudio waves require WAV output, got extension {path.suffix!r}")

        save_file(path, write_wav(self.audio()))
        return [path]

    def replace(
        self,
        source: WaveSource,
        *,
        loop: Loop = True,
        sample_format: SampleFormat | int | None = None,
        quality: Quality = Quality.CONSOLE,
    ) -> None:
        """Replace wave data without changing its index.

        JAudio accepts audio or WAV input. Other families also accept compatible native wave files.
        """
        archive, wave_archive = self.archive, self.wave_archive
        if not _has_wave_files(archive):
            jaudio_waves.replace_wave(
                archive.model,
                wave_archive,
                self.index,
                _audio_source(source),
                loop=loop,
                sample_format=sample_format,
                quality=quality,
            )
            return

        wave = wave_file(archive, wave_archive, source, loop, sample_format, quality)
        wave_contents.replace_wave(archive.model, wave_archive, self.index, wave)

    def set_loop(self, loop: tuple[int, int] | None) -> None:
        """Set sample-index loop bounds or disable looping with None.

        The end index is exclusive.
        """
        model = self.archive.model
        if not _has_wave_files(self.archive):
            jaudio_waves.set_wave_loop(model, self.wave_archive, self.index, loop)
            return

        wave_contents.set_wave_loop(model, self.wave_archive, self.index, loop)

    def remove(self, *, replacement: "Wave | None" = None, with_unused: bool = False) -> None:
        """Remove a wave and renumber references to later waves.

        Args:
            replacement: Substitute for existing references. It must belong to the same wave archive.
            with_unused: Also remove the wave-sound entries that name the
                wave but that no sound plays. Without it, such an entry
                refuses the removal like any other reference.
        """
        if not _has_wave_files(self.archive):
            raise UnsupportedError(f"cannot remove wave {self.index} from a JAudio AW file: wave IDs must be preserved")

        if replacement is not None and replacement.wave_archive is not self.wave_archive:
            raise ArgumentError(f"replacement wave {replacement.index} belongs to a different wave archive")

        model = self.archive.model
        if with_unused and replacement is None:
            cleanup.remove_wave_with_unused(model, self.wave_archive, self.index)
            return

        other = None if replacement is None else replacement.index
        wave_contents.remove_wave(model, self.wave_archive, self.index, replacement=other)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Wave):
            return False

        return other.wave_archive is self.wave_archive and other.index == self.index

    def __hash__(self) -> int:
        return hash((id(self.wave_archive), self.index))

    def __repr__(self) -> str:
        return f"<Wave {self.index} of {self.wave_archive!r}>"


def _has_wave_files(archive: "Archive") -> bool:
    return not capabilities_of(archive.model).wave_systems


def _audio_source(source: WaveSource) -> Audio | bytes:
    if isinstance(source, Audio):
        return source

    data, _ = read_file(source)
    try:
        detected = detect(data)
    except FormatError:
        detected = None

    if detected is not None and detected.kind is FileKind.WAVE:
        named = platform_named(detected.family, detected.platform)
        raise UnsupportedError(f"cannot use a {named!r} native wave in JAudio. Supply audio or a WAV file")

    return data


def wave_file(
    archive: "Archive",
    wave_archive: WaveArchiveData,
    source: WaveSource,
    loop: Loop,
    sample_format: SampleFormat | int | None,
    quality: Quality,
) -> bytes:
    """Encode audio or preserve a compatible native wave file.

    Native files from incompatible platforms are rejected. Audio input uses the target wave archive's encoding settings.
    """
    if not isinstance(source, Audio):
        data, _ = read_file(source)
        try:
            detected = detect(data)
        except FormatError:
            detected = None

        if detected is not None and detected.kind is FileKind.WAVE:
            family, platform = archive.family, archive.platform
            if not is_file_compatible(
                detected.family, detected.platform, target_family=family, target_platform=platform
            ):
                named = platform_named(detected.family, detected.platform)
                raise UnsupportedError(f"wave platform is {named!r}, expected {platform_named(family, platform)!r}")

            return data

        source = data

    audio = audio_of(source, loop, quality)
    return wave_for(archive.model, wave_archive, audio, sample_format, quality)


register(WaveArchiveData, WaveArchive)
