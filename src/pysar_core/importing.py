"""Import audio and music-tool files into editable archive items.

import_file() selects a conversion from the destination item and source extension. Native bank imports can include
companion wave archives. Each import records one undoable edit.

read_audio_file() decodes a file for callers that encode it themselves: a WAV file with its smpl chunk, a FLAC, Ogg
Vorbis or MP3 file with its loop tags (codec.audio_files), or a wave file of any platform. AUDIO_EXTENSIONS lists what
it reads.

A stream sound of file type AAC gets new audio as a stream file of the archive's own format, since nothing here encodes
AAC. It becomes a plain stream sound with a file of its own. Sounds sharing the AAC file keep it.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from pysar_core.codec import audio_files
from pysar_core.codec.audio import Audio
from pysar_core.convert.archive import import_midi, import_soundfont
from pysar_core.convert.encoding import Loop, SampleFormat, sample_format_code
from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.filesystem import FileSource, StrPath, read_file
from pysar_core.formats import FileKind, riff
from pysar_core.formats.detection import detect
from pysar_core.formats.support import format_of
from pysar_core.formats.wav import SamplerInfo, read_sampler, read_wav
from pysar_core.model import SoundArchive
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.file_imports import PLAYED_KINDS, replace_file
from pysar_core.model.files import WaveArchive
from pysar_core.model.items import Bank, SequenceSound, Sound, StreamSound, WaveSound, describe
from pysar_core.model.sequence_files import mml_sequence, replace_sequence
from pysar_core.model.sources import SoundSelector, find_sound_or_bank
from pysar_core.model.stream_edits import replace_stream_audio
from pysar_core.model.stream_regions import KeptRegions
from pysar_core.model.wave_sound_edits import replace_wave_sound_audio, replace_wave_sound_wave
from pysar_core.opening import ArchiveWrapper, model_of
from pysar_core.platform import Family, Platform
from pysar_core.quality import Quality
from pysar_core.sounds import sound_formats

MIDI_EXTENSIONS = (".mid", ".midi")
INSTRUMENT_EXTENSIONS = (".dls", ".sf2")


def _wave_extensions() -> tuple[str, ...]:
    found = []
    for family in Family:
        try:
            found.append(FileKind.WAVE.extension(family))
        except ValueError:
            continue

    return tuple(dict.fromkeys(found))


WAVE_EXTENSIONS = _wave_extensions()
# Extensions of the files import_file() encodes anew for wave and stream sounds.
DECODED_EXTENSIONS = (".wav", *audio_files.EXTENSIONS)
AUDIO_EXTENSIONS = (*DECODED_EXTENSIONS, *WAVE_EXTENSIONS)


@dataclass(frozen=True, slots=True)
class AudioFile:
    """A file read_audio_file() decoded.

    family and platform are a wave file's, None otherwise. sampler is the smpl chunk of a WAV or FLAC file, None without
    one.
    """

    audio: Audio
    data: bytes
    family: Family | None = None
    platform: Platform | None = None
    sampler: SamplerInfo | None = None


def read_audio_file(source: FileSource, *, quality: Quality = Quality.CONSOLE) -> AudioFile:
    """Decode a WAV, FLAC, Ogg Vorbis or MP3 file or a wave file of any platform, told apart by content.

    Raises:
        FormatError: If the data is damaged or no known format. Errors of a FLAC, Ogg Vorbis or MP3 file name it.
        UnsupportedError: If it's another kind of file, like a stream.
    """
    data, path = read_file(source)
    if riff.form_type(data) == b"WAVE":
        audio = read_wav(data, dither=quality is Quality.BEST)
        return AudioFile(audio, data, sampler=read_sampler(data))

    if audio_files.format_of(data) is not None:
        try:
            decoded = audio_files.decode(data)
        except (FormatError, UnsupportedError) as err:
            if path is None:
                raise
            # Keep the code and place, which callers turn into their own wording
            kind = UnsupportedError if isinstance(err, UnsupportedError) else FormatError
            raise kind(
                f"cannot read {path.name!r}: {err}", code=getattr(err, "code", None), where=getattr(err, "where", None)
            ) from err
        return AudioFile(decoded.audio, data, sampler=decoded.sampler)

    detected = detect(data)
    if detected.kind is not FileKind.WAVE:
        raise UnsupportedError(f"expected a WAV, FLAC, Ogg Vorbis, MP3 or wave file, got {detected.magic!r}")

    family, platform = detected.family, detected.platform
    contents = format_of(family, platform, FileKind.WAVE).read(data)
    return AudioFile(sound_formats(family, platform).wave_audio(contents), data, family, platform)


def import_file(
    archive: SoundArchive | ArchiveWrapper,
    item: SoundSelector | Bank | WaveArchive,
    source: StrPath,
    *,
    loop: Loop = True,
    sample_format: SampleFormat | int | None = None,
    quality: Quality = Quality.CONSOLE,
    regions: KeptRegions | Sequence[tuple[int, int]] = KeptRegions.AUTO,
) -> list[str]:
    """Replace an item's contents in one undoable edit.

    Audio encoding options follow convert.encoding.encode().

    Args:
        regions: What a stream sound's new audio does with the old regions (model.stream_regions.kept_regions()).

    Returns:
        Conversion warnings for DLS and SoundFont imports, and regions a stream dropped. Otherwise an empty list.
    """
    archive = model_of(archive)
    if not isinstance(item, WaveArchive):
        item = find_sound_or_bank(archive, item)

    path = Path(source)
    extension = path.suffix.lower()
    family = archive.family
    if extension in DECODED_EXTENSIONS and isinstance(item, WaveSound):
        audio = read_audio_file(path, quality=quality).audio
        replace_wave_sound_audio(archive, item, audio, loop=loop, sample_format=sample_format, quality=quality)
    elif extension in DECODED_EXTENSIONS and isinstance(item, StreamSound):
        audio = read_audio_file(path, quality=quality).audio
        kept = replace_stream_audio(
            archive, item, audio, loop=loop, sample_format=sample_format, quality=quality, regions=regions
        )
        if kept is not None and kept.dropped and kept.how is not KeptRegions.NONE:
            return [f"dropped {kept.dropped} of {kept.kept + kept.dropped} regions past the new audio's end"]
    elif extension in MIDI_EXTENSIONS and isinstance(item, SequenceSound):
        import_midi(archive, item, path.read_bytes())
    elif extension == ".mml" and isinstance(item, SequenceSound):
        sequence = mml_sequence(archive, path.read_text(encoding="utf-8"))
        replace_sequence(archive, item, sequence)
    elif extension in INSTRUMENT_EXTENSIONS and isinstance(item, Bank):
        return import_soundfont(
            archive,
            item,
            path.read_bytes(),
            sample_format=sample_format_code(sample_format, archive.target),
            closely=quality is Quality.BEST,
        )
    elif isinstance(item, WaveSound) and extension == FileKind.WAVE.extension(family):
        replace_wave_sound_wave(archive, item, path.read_bytes())
    elif extension == _kind_of(item).extension(family):
        waves = _companion_waves(archive, path, _kind_of(item))
        replace_file(archive, item, path.read_bytes(), waves)
    else:
        raise UnsupportedError(f"cannot import {str(path)!r} into {describe(item)}")

    return []


def _kind_of(item: Sound | Bank | WaveArchive) -> FileKind:
    if isinstance(item, WaveArchive):
        return FileKind.WAVE_ARCHIVE

    kind = PLAYED_KINDS.get(type(item))
    if kind is None:
        raise UnsupportedError(f"cannot replace file contents for {describe(item)}: no playable file")

    return kind


def _companion_waves(archive: SoundArchive, path: Path, kind: FileKind) -> bytes | None:

    # Older Wii exports store bank and wave-sound samples in a companion wave archive.
    wave_archive_items = capabilities_of(archive).wave_archive_items
    if wave_archive_items or kind not in (FileKind.BANK, FileKind.WAVE_SOUND):
        return None

    extension = FileKind.WAVE_ARCHIVE.extension(archive.family)
    companion = path.with_suffix(extension)
    return companion.read_bytes() if companion.is_file() else None
