"""Import audio and music-tool files into editable archive items.

import_file() selects a conversion from the destination item and source extension. Native bank imports can include
companion wave archives. Each import records one undoable edit.
"""

from pathlib import Path

from pysar_core.convert.archive import import_midi, import_soundfont
from pysar_core.convert.encoding import Loop, SampleFormat, sample_format_code
from pysar_core.errors import UnsupportedError
from pysar_core.filesystem import StrPath
from pysar_core.formats import FileKind
from pysar_core.model import SoundArchive
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.file_imports import PLAYED_KINDS, replace_file
from pysar_core.model.files import WaveArchive
from pysar_core.model.items import Bank, SequenceSound, Sound, StreamSound, WaveSound, describe
from pysar_core.model.sequence_files import mml_sequence, replace_sequence
from pysar_core.model.sources import SoundSelector, find_sound_or_bank
from pysar_core.model.stream_edits import replace_stream_audio
from pysar_core.model.wave_sound_edits import replace_wave_sound_audio, replace_wave_sound_wave
from pysar_core.opening import ArchiveWrapper, model_of
from pysar_core.quality import Quality

MIDI_EXTENSIONS = (".mid", ".midi")
INSTRUMENT_EXTENSIONS = (".dls", ".sf2")


def import_file(
    archive: SoundArchive | ArchiveWrapper,
    item: SoundSelector | Bank | WaveArchive,
    source: StrPath,
    *,
    loop: Loop = True,
    sample_format: SampleFormat | int | None = None,
    quality: Quality = Quality.CONSOLE,
) -> list[str]:
    """Replace an item's contents in one undoable edit.

    Audio encoding options follow convert.encoding.encode().

    Returns:
        Conversion warnings for DLS and SoundFont imports. Other formats return an empty list.
    """
    archive = model_of(archive)
    if not isinstance(item, WaveArchive):
        item = find_sound_or_bank(archive, item)

    path = Path(source)
    extension = path.suffix.lower()
    family = archive.family
    if extension == ".wav" and isinstance(item, WaveSound):
        replace_wave_sound_audio(archive, item, path, loop=loop, sample_format=sample_format, quality=quality)
    elif extension == ".wav" and isinstance(item, StreamSound):
        replace_stream_audio(archive, item, path, loop=loop, sample_format=sample_format, quality=quality)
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
