"""Choose sound and instrument exporters from destination file extensions.

export() accepts archives or standalone files. It preserves native files when possible and renders audio for WAV or
other stream formats. Bank exports can include a companion wave archive. export_tracks() writes each track separately.
export_programs() writes some programs of a bank. MIDI exports capture a performance. MML exports keep the complete
sequence code.
"""

import re
from collections.abc import Collection
from pathlib import Path

from pysar_core.codec import aac
from pysar_core.convert.archive import bank_to_dls, bank_to_soundfont
from pysar_core.convert.encoding import EXTENSIONS, SampleFormat, encode_audio
from pysar_core.convert.midi import to_midi
from pysar_core.errors import ArgumentError, NotFoundError, RenderError, UnsupportedError
from pysar_core.exporting.audio import ExportOptions, exported_audio, wav_file
from pysar_core.filesystem import StrPath, save_file
from pysar_core.formats import FileKind, nxopus
from pysar_core.formats.detection import detect
from pysar_core.formats.support import format_of
from pysar_core.model import SoundArchive, sources, wave_contents
from pysar_core.model.external_files import ExternalFiles
from pysar_core.model.files import RawWaveData
from pysar_core.model.history import History
from pysar_core.model.items import Bank, SequenceSound, StreamFileType, StreamSound, WaveSound, describe
from pysar_core.model.loose_files import LooseFile
from pysar_core.model.sources import SoundSelector, find_sound, find_sound_or_bank
from pysar_core.model.wave_archive_numbers import relayout_wave_ids
from pysar_core.opening import Source, open
from pysar_core.playback.options import OWN_WAY, Variation
from pysar_core.playback.sequences import start_label, variation_to_midi
from pysar_core.playback.tracks import selected_channels, sequence_tracks, stream_tracks
from pysar_core.quality import Quality
from pysar_core.sequence.languages import AnySequence, language_for
from pysar_core.sounds import StreamTrack, sound_formats

MIDI_EXTENSIONS = (".mid", ".midi")
# The file of a stream sound of file type AAC, as the game stores it
AAC_EXTENSION = ".aac"
# The Nintendo Opus file of a Switch stream sound of file type Opus, as the game stores it
OPUS_EXTENSION = ".opus"
INSTRUMENT_FILES = {".dls": bank_to_dls, ".sf2": bank_to_soundfont}
UNVARIED_EXTENSIONS = (".mml", *INSTRUMENT_FILES)


def export(
    source: Source,
    name: SoundSelector | Bank | None = None,
    *,
    to: StrPath,
    loops: int = 0,
    directory: ExternalFiles | StrPath | None = None,
    tracks: Collection[int] | None = None,
    variation: Variation | None = None,
    quality: Quality = Quality.CONSOLE,
    sample_format: SampleFormat | int | None = None,
) -> list[Path]:
    """Write selected audio or instruments and return the destination paths.

    Native extensions preserve stored data when possible. Playback options affect rendered audio and MIDI.

    Args:
        name: Archive sound or bank selector. Standalone wave archives use an index. MIDI exports can use a start label.
        loops: Additional passes through an archive sound's loop.
        sample_format: Encoding used for new native stream or wave files.
    """
    options = ExportOptions(loops, directory, tracks, variation, quality)
    files = exported_files(open(source), name, Path(to), options, sample_format)
    for written, data in files.items():
        save_file(written, data)

    return list(files)


def exported_files(
    opened: SoundArchive | LooseFile,
    name: SoundSelector | Bank | None,
    path: Path,
    options: ExportOptions,
    sample_format: SampleFormat | int | None = None,
) -> dict[Path, bytes]:
    """Build the files export() writes, by destination path. Companion files go next to path."""
    extension = path.suffix.lower()
    _check_options(options, path)
    if extension == ".wav":
        return {path: wav_file(opened, _sound_name(name), options)}
    if extension in MIDI_EXTENSIONS:
        return {path: _midi(opened, name, options.variation)}
    if extension == ".mml":
        sequence = _sequence(opened, name)
        return {path: language_for(sequence).to_mml(sequence).encode()}
    if extension in INSTRUMENT_FILES:
        return {path: _instruments(opened, name, extension)}

    stored = _stored_files(opened, name, path, options)
    if stored is not None:
        return stored
    if extension in EXTENSIONS:
        audio = exported_audio(opened, _sound_name(name), options)
        return {path: encode_audio(audio, extension, sample_format, quality=options.quality)}
    if isinstance(opened, LooseFile):
        raise UnsupportedError(f"cannot export {opened.magic!r} file to {str(path)!r}")

    item = find_sound_or_bank(opened, name)
    raise UnsupportedError(f"cannot export {describe(item)} to {str(path)!r}")


def export_tracks(
    source: Source,
    name: SoundSelector | None = None,
    *,
    to: StrPath,
    extension: str = ".wav",
    loops: int = 0,
    directory: ExternalFiles | StrPath | None = None,
    variation: Variation | None = None,
    quality: Quality = Quality.CONSOLE,
) -> list[Path]:
    """Export separate track files and return their paths.

    Files use the sound or source filename followed by _track and the track number. Path separators in sound names
    become underscores. Existing destination files are replaced.

    Args:
        to: Directory to create or reuse.
        extension: Audio format suffix with a leading dot.
    """
    if not re.fullmatch(r"\.[A-Za-z0-9]+", extension):
        raise ArgumentError(f"expected an audio extension such as '.wav', got {extension!r}")

    opened = open(source)
    folder = Path(to)
    folder.mkdir(parents=True, exist_ok=True)
    base = _base_name(opened, name)
    written = []
    for number in _track_numbers(opened, name, directory):
        path = folder / f"{base}_track{number}{extension}"
        written += export(
            opened,
            name,
            to=path,
            loops=loops,
            directory=directory,
            tracks=[number],
            variation=variation,
            quality=quality,
        )

    return written


def export_programs(
    archive: SoundArchive,
    bank: Bank,
    programs: Collection[int],
    *,
    to: StrPath,
    directory: ExternalFiles | StrPath | None = None,
) -> list[Path]:
    """Write some programs of a bank as DLS, SoundFont or the platform's bank file and return the paths.

    Programs keep their numbers. The platform's bank file is the stored one with the other programs left empty. A Wii
    bank's wave archive is written next to it whole.

    Raises:
        NotFoundError: If a program plays nothing.
        UnsupportedError: If the extension is none of these.
    """
    path = Path(to)
    extension = path.suffix.lower()
    played = sources.instruments_of(archive, bank).bank.programs
    for number in programs:
        if not 0 <= number < len(played) or played[number] is None:
            raise NotFoundError(f"program {number!r} of {describe(bank)} plays nothing")

    if extension in INSTRUMENT_FILES:
        files = {path: INSTRUMENT_FILES[extension](archive, bank, programs=programs)}
    else:
        files = _stored_programs(archive, bank, programs, path, directory)

    for written, data in files.items():
        save_file(written, data)

    return list(files)


def _stored_programs(
    archive: SoundArchive, bank: Bank, programs: Collection[int], path: Path, directory: ExternalFiles | StrPath | None
) -> dict[Path, bytes]:
    data = sources.file_data(archive, bank, directory)
    detected = detect(data)
    family, platform = detected.family, detected.platform
    instruments = None
    if path.suffix.lower() == detected.kind.extension(family):
        file_format = format_of(family, platform, detected.kind)
        contents = file_format.read(data)
        instruments = sound_formats(family, platform).bank_instruments(contents)

    if instruments is None:
        raise UnsupportedError(f"cannot export programs of {describe(bank)} to {str(path)!r}")

    # A history of its own records the changes to the parsed copy the way bank edits make them
    history = History(limit=0)
    with history.edit("Keep programs"):
        for number in range(len(instruments)):
            if number not in programs:
                history.replace(instruments, number, None)

        relayout_wave_ids(history, contents)

    files = {path: file_format.write(contents)}
    wave_archive = bank.file.wave_archive if bank.file is not None else None
    if wave_archive is not None and not isinstance(wave_archive, RawWaveData):
        files[path.with_suffix(FileKind.WAVE_ARCHIVE.extension(family))] = wave_archive.data

    return files


def _track_numbers(
    opened: SoundArchive | LooseFile, name: SoundSelector | None, directory: ExternalFiles | StrPath | None
) -> list[int]:
    if isinstance(opened, SoundArchive):
        sound = find_sound(opened, name)
        if isinstance(sound, SequenceSound):
            return sequence_tracks(opened, sound)

    return list(range(len(stream_tracks(opened, name, directory=directory))))


def _check_options(options: ExportOptions, path: Path) -> None:
    extension = path.suffix.lower()
    if options.tracks is not None and extension in (*MIDI_EXTENSIONS, *UNVARIED_EXTENSIONS):
        raise UnsupportedError(f"track selection requires an audio format, got {str(path)!r}")

    if options.variation is not None and extension in UNVARIED_EXTENSIONS:
        raise UnsupportedError(f"variations require audio or MIDI, got {str(path)!r}")


def _sound_name(name: SoundSelector | Bank | None) -> SoundSelector | None:
    if isinstance(name, Bank):
        raise UnsupportedError(f"cannot render {describe(name)} without a sequence")

    return name


def _midi(opened: SoundArchive | LooseFile, name: SoundSelector | Bank | None, variation: Variation | None) -> bytes:
    if isinstance(opened, SoundArchive):
        sound = find_sound(opened, _sound_name(name))
        if not isinstance(sound, SequenceSound):
            raise UnsupportedError(f"expected a sequence sound, got {describe(sound)}")

        variation = OWN_WAY if variation is None else variation
        return variation_to_midi(opened, sound, variation)

    if variation is not None:
        raise UnsupportedError(f"variations require an archive sequence sound, got {opened.magic!r}")

    if name is not None and not isinstance(name, str):
        raise ArgumentError(f"expected a sequence label name, got {name!r}")

    sequence = _sequence(opened, None)
    label = start_label(sequence, name)
    return to_midi(sequence, label, name=label)


def _sequence(opened: SoundArchive | LooseFile, name: SoundSelector | Bank | None) -> AnySequence:
    if isinstance(opened, SoundArchive):
        sound = find_sound(opened, _sound_name(name))
        if not isinstance(sound, SequenceSound):
            raise UnsupportedError(f"expected a sequence sound, got {describe(sound)}")

        return sources.code_of(opened, sound)[0]

    if opened.kind is not FileKind.SEQUENCE:
        raise UnsupportedError(f"expected a sequence file, got {opened.magic!r}")

    return sound_formats(opened.family, opened.platform).sequence_of(opened.contents)


def _instruments(opened: SoundArchive | LooseFile, name: SoundSelector | Bank | None, extension: str) -> bytes:
    if isinstance(opened, LooseFile):
        raise UnsupportedError(f"instrument export requires an archive bank and its waves, got {opened.magic!r}")

    item = find_sound_or_bank(opened, name)
    if isinstance(item, SequenceSound):
        item = sources.bank_of(item)

    if not isinstance(item, Bank):
        raise UnsupportedError(f"no instruments to export from {describe(item)}")

    return INSTRUMENT_FILES[extension](opened, item)


def _stored_files(
    opened: SoundArchive | LooseFile, name: SoundSelector | Bank | None, path: Path, options: ExportOptions
) -> dict[Path, bytes] | None:
    tracks, directory = options.tracks, options.directory
    family = opened.family
    extension = path.suffix.lower()
    if isinstance(opened, LooseFile):
        return _stored_loose_files(opened, name, path, options)

    item = find_sound_or_bank(opened, name)
    if isinstance(item, WaveSound) and extension == FileKind.WAVE.extension(family):
        return {path: _played_wave(opened, item, options)}

    if isinstance(item, StreamSound) and item.file_type is StreamFileType.AAC:
        # An AAC sound's file is plain ADTS, which detect() doesn't know. .aac keeps it as it is.
        if extension != AAC_EXTENSION:
            return None
        if options.variation is not None or tracks is not None:
            raise UnsupportedError(f"native export of {describe(item)} keeps its AAC file whole")
        data = sources.file_data(opened, item, directory)
        # A damaged file is refused, not copied. Decoding it finds damage the frame headers don't show.
        try:
            aac.decode(data)
        except aac.DamagedAacError as err:
            stored = item.file.external_path if item.file is not None else None
            raise RenderError(f"the AAC file {stored!r} of {describe(item)} is damaged from frame {err.frame}") from err
        return {path: data}

    if isinstance(item, StreamSound) and item.file_type is StreamFileType.OPUS:
        if extension != OPUS_EXTENSION:
            return None
        if options.variation is not None or tracks is not None:
            raise UnsupportedError(f"native export of {describe(item)} keeps its Opus file whole")
        return {path: sources.file_data(opened, item, directory)}

    data = sources.file_data(opened, item, directory)
    if extension != detect(data).kind.extension(family):
        return None

    if options.variation is not None:
        raise UnsupportedError(f"native export of {describe(item)} cannot include a variation")

    if tracks is not None:
        if not isinstance(item, StreamSound):
            raise UnsupportedError(f"native export of {describe(item)} cannot select tracks")

        available_tracks = stream_tracks(opened, item, directory=directory)
        data = _with_tracks(data, available_tracks, tracks)

    files = {path: data}
    wave_archive = item.file.wave_archive if item.file is not None else None
    # Raw samples have no standalone wave-archive header to export.
    if wave_archive is not None and not isinstance(wave_archive, RawWaveData):
        companion = path.with_suffix(FileKind.WAVE_ARCHIVE.extension(family))
        files[companion] = wave_archive.data

    return files


def _stored_loose_files(
    opened: LooseFile, name: SoundSelector | Bank | None, path: Path, options: ExportOptions
) -> dict[Path, bytes] | None:
    tracks = options.tracks
    family = opened.family
    extension = path.suffix.lower()
    if opened.kind is FileKind.WAVE_ARCHIVE and isinstance(name, int):
        wave_extension = FileKind.WAVE.extension(family)
        if extension != wave_extension:
            return None

        formats = sound_formats(opened.family, opened.platform)
        waves = formats.wave_archive_files(opened.contents)
        assert waves is not None
        if not 0 <= name < len(waves):
            raise NotFoundError(f"wave index {name!r} is outside the archive range 0 <= index < {len(waves)}")

        if options.variation is not None:
            raise UnsupportedError(f"variations require an archive sequence sound, got {opened.magic!r}")

        # SWAR entries omit the SWAV header required by standalone decoders.
        data = formats.wave_file(waves[name])
        if tracks is not None:
            data = _with_tracks(data, stream_tracks(opened, name), tracks)
        return {path: data}

    whole = isinstance(opened.contents, aac.AdtsFile | nxopus.OpusFile)
    if name is not None or extension != _loose_extension(opened):
        return None

    if options.variation is not None:
        raise UnsupportedError(f"variations require an archive sequence sound, got {opened.magic!r}")

    data = opened.to_bytes()
    if tracks is not None and whole:
        raise UnsupportedError(f"native export of an {opened.magic!r} file keeps it whole")
    if tracks is not None:
        data = _with_tracks(data, stream_tracks(opened), tracks)

    return {path: data}


def _loose_extension(opened: LooseFile) -> str:
    if isinstance(opened.contents, aac.AdtsFile):
        return AAC_EXTENSION

    if isinstance(opened.contents, nxopus.OpusFile):
        return OPUS_EXTENSION

    return opened.kind.extension(opened.family)


def _played_wave(archive: SoundArchive, sound: WaveSound, options: ExportOptions) -> bytes:
    if options.tracks is not None or options.variation is not None:
        raise UnsupportedError(f"wave sound {sound.name!r} supports neither track selection nor variations")

    wave_archive, index = sources.wave_of(archive, sound)
    return wave_contents.wave(archive, wave_archive, index)


def _with_tracks(data: bytes, available_tracks: list[StreamTrack], tracks: Collection[int]) -> bytes:
    # Re-encoding selected channels would add another lossy compression pass.
    channels = selected_channels(available_tracks, tracks)
    detected = detect(data)
    if detected.kind is not FileKind.STREAM:
        return data

    file_format = format_of(detected.family, detected.platform, detected.kind)
    formats = sound_formats(detected.family, detected.platform)
    return file_format.write(formats.keep_channels(file_format.read(data), channels))


def _base_name(opened: SoundArchive | LooseFile, name: SoundSelector | None) -> str:
    if isinstance(opened, SoundArchive):
        sound = find_sound(opened, name)
        return re.sub(r"[/\\]", "_", sound.name) if sound.name else f"sound{opened.sounds.index(sound)}"

    return opened.path.stem if opened.path is not None else "stream"
