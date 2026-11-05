"""Attach the files referenced by a loaded JAudio1 archive.

attach_companions() resolves packed sequences and external waves relative to the archive folder. It records original
data for selective saving. Name-only stream references remain lazy.
"""

from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from pysar_core.errors import FormatError, PysarCoreError
from pysar_core.formats import FileKind
from pysar_core.formats.jaudio import barc
from pysar_core.model.external_files import find_external_file
from pysar_core.model.files import SoundFile, StoredFile
from pysar_core.model.items import StreamSound
from pysar_core.model.jaudio1.layout import SEQUENCE_RARC, Layout, OnDisk, layout_of
from pysar_core.model.jaudio1.loading import declared
from pysar_core.model.jaudio1.sound_names import attach_names
from pysar_core.model.jaudio_game.discovery import FolderIndex, relocated, sequence_rarc
from pysar_core.model.jaudio_game.discovery import root_in as family_root_in
from pysar_core.platform import Family

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


def root_in(folder: Path) -> Path | None:
    return family_root_in(folder, Family.JAUDIO1)


def attach_companions(archive: "SoundArchive") -> None:
    """Populate a loaded archive from its directory without recording edits.

    Original file snapshots are retained for selective companion saves.
    """
    folder = archive.directory
    layout = layout_of(archive)
    if folder is None or layout is None:
        return

    index = FolderIndex(folder)
    on_disk = layout.on_disk = OnDisk(folder)
    if layout.sequence_index is None:
        _attach_numbered(archive, index, layout)
    else:
        on_disk.opened_sequences = _attach_sequences(index, layout)

    attach_names(archive, index, layout)

    for wave_archive in archive.wave_archives:
        stored = wave_archive.external_path
        if stored is None or not wave_archive.is_empty:
            continue

        wave_archive.external_path = stored = relocated(index, stored)
        path = find_external_file(folder, stored)
        if path is not None:
            wave_archive.hold_data(path.read_bytes())

    held: list[StoredFile] = [*layout.sequence_files.values(), *archive.wave_archives]
    for each in held:
        if not each.is_empty:
            on_disk.opened[id(each)] = each, each.snapshot()
            on_disk.sizes[id(each)] = each.size

    for sound in archive.sounds:
        file = sound.file if isinstance(sound, StreamSound) else None
        if file is not None and file.external_path is not None:
            file.external_path = relocated(index, file.external_path)


def _attach_sequences(index: FolderIndex, layout: Layout) -> memoryview | None:
    stored = layout.sequence_archive
    sequence_index = layout.sequence_index
    if stored is None or sequence_index is None:
        return None

    found = relocated(index, stored)
    if found != stored:
        for file in layout.sequence_files.values():
            path = file.external_path
            if path is not None and path.startswith(f"{stored}/"):
                file.external_path = found + path[len(stored) :]

        layout.sequence_archive = found

    on_disk = find_external_file(index.folder, found)
    if on_disk is None:
        return None

    try:
        data = memoryview(on_disk.read_bytes())
        sequences = barc.read_archive(sequence_index, data)
    except PysarCoreError as error:
        raise FormatError(f"cannot read sequence archive {found!r}") from error

    for number, sequence in enumerate(sequences):
        held = layout.sequence_files.get(number)
        if sequence is not None and held is not None and held.is_empty:
            held.hold_data(sequence)

    return data


def _attach_numbered(archive: "SoundArchive", index: FolderIndex, layout: Layout) -> None:
    files = layout.sequence_files
    found = sequence_rarc(index, set(files), SEQUENCE_RARC)
    if found is None:
        return

    layout.sequence_archive, sequences = found
    engine = layout.engine
    named = layout.game.se_engine_file
    names = {id(member): name for name, member in sequences.walk()}
    for file_id, member in sorted(sequences.file_ids(), key=lambda pair: pair[0]):
        name = names[id(member)]
        numbered = files.get(file_id)
        own_name = PurePosixPath(name).name.casefold()
        is_named = named is not None and own_name == named.casefold()
        if numbered is None and engine is not None and is_named:
            numbered = files[file_id] = engine

        if numbered is not None and not numbered.is_empty:
            continue

        try:
            data = member.contents()
        except PysarCoreError as error:
            raise FormatError(f"cannot read sequence member {name!r} in {layout.sequence_archive!r}") from error

        path = f"{layout.sequence_archive}/{name}"
        if numbered is None:
            numbered = files[file_id] = SoundFile(declared=declared(FileKind.SEQUENCE))
            archive.files.append(numbered)

        numbered.external_path = path
        numbered.hold_data(data)
