"""Assemble standalone sound files into an in-memory archive.

archive_of() connects sequence files to banks and their wave archives. Files must share a format family and platform.
Wii banks use the wave archive immediately after them. Newer formats use the order of supplied wave archives.
"""

from collections.abc import Sequence

from pysar_core.errors import EditError
from pysar_core.filesystem import FileSource
from pysar_core.formats import FileKind
from pysar_core.formats.support import Target
from pysar_core.handles.archive import Archive
from pysar_core.model import sequence_files, wave_contents
from pysar_core.model.archive import SoundArchive
from pysar_core.model.files import SoundFile, WaveArchive
from pysar_core.model.items import Bank, Player, SequenceSound, WaveSound
from pysar_core.model.loose_files import LooseFile
from pysar_core.opening import open
from pysar_core.platform import Family

PLAYER_NAME = "PLAYER"
PLAYED_AT_ONCE = 4


def archive_of(files: Sequence[LooseFile | FileSource]) -> Archive:
    """Build an unsaved archive from related standalone sound files.

    The new archive starts with empty undo history. Its banks are available to every imported sequence.
    """
    opened = [_loose(file) for file in files]
    if not opened:
        raise EditError("cannot assemble an archive from an empty file list")

    family, platform = opened[0].family, opened[0].platform
    for file in opened[1:]:
        if file.platform is not platform:
            raise EditError(f"file {file.magic!r} uses platform {file.platform.value!r}, expected {platform.value!r}")
        if file.family is not family:
            raise EditError(f"file {file.magic!r} uses family {file.family.name!r}, expected {family.name!r}")

    archive = SoundArchive(Target.newest(platform, family))
    archive.players.append(Player(PLAYER_NAME, PLAYED_AT_ONCE))
    _add_files(archive, opened)

    # Loading starts a new revision so cached lookups cannot retain construction-time results.
    archive.history.clear()
    return Archive(archive)


def _loose(file: LooseFile | FileSource) -> LooseFile:
    opened = open(file)
    if not isinstance(opened, LooseFile):
        raise EditError(f"expected a standalone sound file, got {type(opened).__name__!r}")

    return opened


def _add_files(archive: SoundArchive, files: list[LooseFile]) -> None:
    wii = archive.family is Family.NW4R
    wave_archives = [_wave_archive(file) for file in files]
    archive.wave_archives = [each for each in wave_archives if each is not None]
    playing = []
    for index, file in enumerate(files):
        following = wave_archives[index + 1] if index + 1 < len(files) else None
        stored = SoundFile(file.to_bytes(), wave_archive=following if wii else None)
        if file.kind in (FileKind.BANK, FileKind.SEQUENCE, FileKind.WAVE_SOUND):
            archive.files.append(stored)

        if file.kind is FileKind.BANK:
            archive.banks.append(Bank(_name(file, "BANK", index), stored))
        elif file.kind is not FileKind.WAVE_ARCHIVE:
            playing.append((index, file, stored))

    for index, file, stored in playing:
        _add_sounds(archive, file, stored, index)


def _add_sounds(archive: SoundArchive, file: LooseFile, stored: SoundFile, index: int) -> None:
    name = _name(file, "SOUND", index)
    if file.kind is FileKind.SEQUENCE:
        archive.sounds.append(_sequence_sound(archive, name, stored))
    elif file.kind is FileKind.WAVE_SOUND:
        player = archive.players[0]
        for entry in range(wave_contents.wave_sound_entry_count(stored)):
            sound = WaveSound(name=f"{name}_{entry}", file=stored, player=player)
            sound.index = entry
            archive.sounds.append(sound)
    else:
        raise EditError(f"cannot assemble an archive from standalone {file.magic!r} files")


def _sequence_sound(archive: SoundArchive, name: str, file: SoundFile) -> SequenceSound:
    sound = SequenceSound(name=name, file=file, player=archive.players[0])
    wii = archive.family is Family.NW4R
    sound.banks = list(archive.banks[:1] if wii else archive.banks)
    labels = sequence_files.labels_of(file)
    if not labels:
        raise EditError(f"sequence {name!r} has no entry label")

    start = sequence_files.label_start(archive, file, labels[0])
    sound.start_offset, sound.track_flags = start
    return sound


def _wave_archive(file: LooseFile) -> WaveArchive | None:
    if file.kind is not FileKind.WAVE_ARCHIVE:
        return None

    return WaveArchive(file.to_bytes(), name=None)


def _name(file: LooseFile, kind: str, index: int) -> str:
    if file.path is not None:
        return file.path.stem

    return f"{kind}_{index}"
