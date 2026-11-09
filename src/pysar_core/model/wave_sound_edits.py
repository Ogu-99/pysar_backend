"""Add wave sounds and replace their audio without changing shared sounds.

Shared entries or waves are copied before replacement. New wave data uses the destination archive format and version.
Wii group copies must agree on the wave archive used by the edited entry.
"""

import copy
from collections.abc import Sequence

from pysar_core.codec.audio import Audio
from pysar_core.convert.encoding import AudioSource, Loop, SampleFormat, audio_of, encode_file
from pysar_core.errors import EditError
from pysar_core.formats import FileKind
from pysar_core.formats.detection import detect
from pysar_core.formats.nw import wsd
from pysar_core.formats.nw.common import ItemType, make_item_id
from pysar_core.formats.nw.notes import WaveId
from pysar_core.formats.nw4r.rwsd import NoteInfo, Rwsd, Wsd, single_note_wsd
from pysar_core.model import group_loads, sources, wave_contents
from pysar_core.model.archive import SoundArchive
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.edit_checks import check_references_to
from pysar_core.model.files import SoundFile, WaveArchive
from pysar_core.model.items import Group, SoundSet, WaveSound, describe
from pysar_core.model.limits import make_room
from pysar_core.model.new_files import new_wave_archive, new_wave_sound_data
from pysar_core.model.sound_sets import new_wave_sound_set
from pysar_core.model.wave_archive_numbers import wave_archives_named_by
from pysar_core.platform import Family
from pysar_core.quality import Quality
from pysar_core.versions import Version


def add_wave_sound(
    archive: SoundArchive,
    sound: WaveSound,
    source: AudioSource,
    *,
    wave_archive: WaveArchive | None = None,
    index: int | None = None,
    loop: Loop = True,
    sample_format: SampleFormat | int | None = None,
    quality: Quality = Quality.CONSOLE,
    groups: Sequence[Group] = (),
) -> None:
    """Add audio and a wave-sound entry in one history edit.

    Args:
        wave_archive: Destination for the encoded wave. None uses the file's only archive or creates one for a new file.
        groups: Groups that must load the new sound or its generated sound set.
    """
    audio = audio_of(source, loop, quality)
    with archive.history.edit(f"Add {describe(sound)}"):
        file, waves = _files_for(archive, sound, wave_archive)
        data = wave_for(archive, waves, audio, sample_format, quality)
        wave = wave_contents.add_wave(archive, waves, data)
        entry = single_note_entry(archive, file, waves, wave)
        number = wave_contents.add_wave_sound_entry(archive, file, entry)
        archive.history.set(sound, "index", number)
        archive.add(sound, index)
        loaded: WaveSound | SoundSet = sound
        if capabilities_of(archive).sound_sets:
            loaded = new_wave_sound_set(archive, sound)

        for group in groups:
            group_loads.load(archive, group, loaded)

        make_room(archive, sound)


def _files_for(
    archive: SoundArchive, sound: WaveSound, wave_archive: WaveArchive | None
) -> tuple[SoundFile, WaveArchive]:
    file = sound.file
    if file is not None:
        return file, _wave_archive_of(archive, file, wave_archive)

    file = new_wave_sound_data(archive)
    archive.history.set(sound, "file", file)
    if archive.family is not Family.NW4R and wave_archive is None:
        wave_archive = new_wave_archive(archive)

    return file, _wave_archive_of(archive, file, wave_archive)


def replace_wave_sound_audio(
    archive: SoundArchive,
    sound: WaveSound,
    source: AudioSource,
    *,
    loop: Loop = True,
    sample_format: SampleFormat | int | None = None,
    quality: Quality = Quality.CONSOLE,
) -> None:
    """Encode replacement audio without changing other sounds that share the entry or wave."""
    check_references_to(archive, sound)
    wave_archive, _ = sources.wave_of(archive, sound)
    audio = audio_of(source, loop, quality)
    data = wave_for(archive, wave_archive, audio, sample_format, quality)
    replace_wave_sound_wave(archive, sound, data)


def replace_wave_sound_wave(archive: SoundArchive, sound: WaveSound, wave: bytes) -> None:
    """Replace a sound with encoded wave data. Shared entries and waves are copied as needed."""
    check_references_to(archive, sound)
    wave_archive, index = sources.wave_of(archive, sound)
    file = sound.file
    if file is None:
        raise EditError(f"cannot replace audio for {describe(sound)} without a file")

    copies = archive.group_copies(file)
    if any(stored.wave_archive is not file.wave_archive for stored in copies):
        raise EditError("cannot replace audio when group copies use different wave archives")

    alone = _entry_users(archive, sound) == [sound]
    with archive.history.edit(f"Replace the audio of {describe(sound)}"):
        if alone and _plays_alone(archive, file, sound.index, wave_archive, index):
            wave_contents.replace_wave(archive, wave_archive, index, wave)
            return

        new_index = wave_contents.add_wave(archive, wave_archive, wave)
        if alone:
            for stored in [file, *copies]:
                played = _played_wave(stored.contents, sound.index)
                archive.history.set(played, "wave_index", new_index)
        else:
            entry = copy.deepcopy(_entries(file.contents)[sound.index])
            _played_wave_of(entry).wave_index = new_index
            number = wave_contents.add_wave_sound_entry(archive, file, entry)
            archive.set(sound, index=number)


def _wave_archive_of(archive: SoundArchive, file: SoundFile, wave_archive: WaveArchive | None) -> WaveArchive:
    if archive.family is Family.NW4R:
        own = file.wave_archive
        if own is None or wave_archive not in (None, own):
            raise EditError("wave sounds on Wii must use their file's wave archive")

        return own

    if wave_archive is not None:
        return wave_archive

    named = sorted(wave_archives_named_by(file))
    if len(named) != 1:
        raise EditError(f"wave sound data uses {len(named)!r} wave archives and requires an explicit destination")

    number = named[0]
    if not 0 <= number < len(archive.wave_archives):
        raise EditError(f"wave sound data names missing wave archive {number!r}")

    return archive.wave_archives[number]


def wave_for(
    archive: SoundArchive,
    wave_archive: WaveArchive,
    audio: Audio,
    sample_format: SampleFormat | int | None,
    quality: Quality,
) -> bytes:
    """Encode a wave using the first existing wave version or the archive target when empty."""
    version = wave_version(archive, wave_archive)
    return encode_file(
        audio, FileKind.WAVE, archive.target, sample_format=sample_format, version=version, quality=quality
    )


def wave_version(archive: SoundArchive, wave_archive: WaveArchive) -> Version | None:
    """Return the version of the wave archive's first wave, None while it has none."""
    waves = wave_contents.waves(archive, wave_archive)
    detected = detect(waves[0]) if waves else None
    return detected.version if detected is not None else None


def single_note_entry(
    archive: SoundArchive, file: SoundFile, wave_archive: WaveArchive, wave: int
) -> Wsd | wsd.WaveSound:
    """Create a single-note entry using the destination file family and wave numbering."""
    if isinstance(file.contents, Rwsd):
        return single_note_wsd(wave)

    number = archive.wave_archives.index(wave_archive)
    archive_id = make_item_id(ItemType.WAVE_ARCHIVE, number)
    wave_id = WaveId(archive_id, wave)
    return wsd.single_note_wave_sound(wave_id, archive.platform)


def _plays_alone(archive: SoundArchive, file: SoundFile, entry: int, wave_archive: WaveArchive, index: int) -> bool:
    files = [file, *archive.group_copies(file)]
    played = [_played_position(archive, stored, entry) for stored in files]
    own = {(id(stored), at) for stored, at in zip(files, played, strict=True)}
    users = wave_contents.wave_user_positions(archive, wave_archive, index)
    return all((id(file), position) in own for file, position in users)


def _played_position(archive: SoundArchive, file: SoundFile, entry: int) -> int:
    parsed = file.peek_contents()
    played = _played_wave(parsed, entry)
    references = wave_contents.wave_references_in(archive, parsed)
    return next(at for at, reference in enumerate(references) if reference is played)


def _entry_users(archive: SoundArchive, sound: WaveSound) -> list[WaveSound]:
    return [
        other
        for other in archive.sounds
        if isinstance(other, WaveSound) and other.file is sound.file and other.index == sound.index
    ]


def _entries(contents: Rwsd | wsd.WaveSoundSet) -> Sequence[Wsd | wsd.WaveSound]:
    return contents.wsds if isinstance(contents, Rwsd) else contents.wave_sounds


def _played_wave(contents: Rwsd | wsd.WaveSoundSet, entry: int) -> NoteInfo | WaveId:
    return _played_wave_of(_entries(contents)[entry])


def _played_wave_of(entry: Wsd | wsd.WaveSound) -> NoteInfo | WaveId:
    note = entry.notes[0]
    return note if isinstance(note, NoteInfo) else note.wave_id
