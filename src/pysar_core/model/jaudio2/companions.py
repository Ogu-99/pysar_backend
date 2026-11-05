"""Attach JAudio2 sequences and wave archives from disk.

Companion discovery resolves paths relative to the archive directory. Streams keep their external paths and remain
unloaded until a caller needs their data.
"""

from pathlib import Path
from typing import TYPE_CHECKING

from pysar_core.errors import PysarCoreError
from pysar_core.formats import FileKind, yaz0
from pysar_core.model.external_files import find_external_file
from pysar_core.model.files import SoundFile
from pysar_core.model.jaudio2.layout import SEQUENCE_ARCHIVE, Layout, SequenceArchive, layout_of
from pysar_core.model.jaudio2.loading import declared
from pysar_core.model.jaudio_game.discovery import FolderIndex, relocated, sequence_rarc
from pysar_core.model.jaudio_game.discovery import root_in as family_root_in
from pysar_core.platform import Family

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


def root_in(folder: Path) -> Path | None:
    return family_root_in(folder, Family.JAUDIO2)


def attach_companions(archive: "SoundArchive") -> None:
    folder = archive.directory
    layout = layout_of(archive)
    if folder is None or layout is None:
        return

    index = FolderIndex(folder)
    _attach_sequences(archive, index, layout)
    for wave_archive in archive.wave_archives:
        stored = wave_archive.external_path
        if stored is None or not wave_archive.is_empty:
            continue

        wave_archive.external_path = stored = relocated(index, stored)
        path = find_external_file(folder, stored)
        if path is not None:
            wave_archive.hold_data(path.read_bytes())
            layout.opened_snapshots[wave_archive] = wave_archive.snapshot()
            layout.loaded_sizes[wave_archive] = wave_archive.size

    for file in layout.stream_paths:
        if file.external_path is not None:
            file.external_path = relocated(index, file.external_path)


def _attach_sequences(archive: "SoundArchive", index: FolderIndex, layout: Layout) -> None:
    found = sequence_rarc(index, set(layout.sequence_ids.values()), SEQUENCE_ARCHIVE)
    if found is None:
        return

    layout.sequence_archive, sequences = found
    on_disk = (index.folder / layout.sequence_archive).read_bytes()
    held = SequenceArchive(on_disk, yaz0.is_yaz0(on_disk), sequences, on_disk)
    names = {id(file): name for name, file in sequences.walk()}
    added: list[SoundFile] = []
    for file_id, member in sorted(sequences.file_ids(), key=lambda pair: pair[0]):
        try:
            data = member.contents()
        except PysarCoreError:
            # Keep unreadable members unchanged in the RARC. Referenced sequences remain unresolved.
            continue

        file = layout.sequence_file(file_id)
        if file is None:
            file = SoundFile(declared=declared(FileKind.SEQUENCE, archive.platform))
            # Root file indices must stay stable when unreferenced RARC members are attached.
            archive.files.append(file)
            added.append(file)
            layout.sequence_ids[file] = file_id

        file.external_path = f"{layout.sequence_archive}/{names[id(member)]}"
        if file.is_empty:
            file.hold_data(data)

        snapshot = file.snapshot()
        held.files.append((member, file, snapshot))
        held.originals[id(snapshot)] = (snapshot, bytes(member.data))
        layout.loaded_sizes[file] = file.size

    archive.provenance.items |= frozenset(added[index] for index in layout.pending_file_marks if index < len(added))
    layout.pending_file_marks.clear()
    layout.sequences = held
