"""Write edited JAudio2 companion files.

Sequence members are rebuilt inside their RARC. Other companions are compared with their opening snapshots so each save
destination receives all edits.
"""

from pathlib import Path
from typing import TYPE_CHECKING

from pysar_core.errors import WriteError
from pysar_core.formats import rarc, yaz0
from pysar_core.model.external_files import find_external_file, write_external_file
from pysar_core.model.files import Serialized, SoundFile, StoredFile
from pysar_core.model.jaudio2.layout import Layout, layout_of
from pysar_core.model.jaudio2.sequence_archive import is_member, stored_data

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


def write_companions(archive: "SoundArchive", folder: Path) -> None:
    """Write edits into a destination folder and restore existing files after undo.

    Unchanged companions absent from the destination are omitted. New folders receive only edits.
    """
    layout = layout_of(archive)
    if layout is None:
        return

    serialized = Serialized()
    _write_sequence_archive(archive, layout, folder)
    for file in _changed_companions(archive, layout, folder, serialized):
        assert file.external_path is not None
        write_external_file(folder, file.external_path, bytes(serialized.data(file)))


def _changed_companions(
    archive: "SoundArchive", layout: Layout, folder: Path, serialized: Serialized
) -> list[StoredFile]:
    changed: list[StoredFile] = []
    stored: list[StoredFile] = [*archive.wave_archives, *archive.files]
    for file in stored:
        if file.external_path is None or file.is_empty:
            continue

        if isinstance(file, SoundFile) and is_member(layout, file):
            continue

        snapshot = layout.opened_snapshots.get(file)
        if snapshot is None or not file.matches_snapshot(snapshot, serialized):
            changed.append(file)
            continue

        found = find_external_file(folder, file.external_path)
        if found is not None and not file.has_data(found.read_bytes()):
            changed.append(file)

    return changed


def _write_sequence_archive(archive: "SoundArchive", layout: Layout, folder: Path) -> None:
    held = layout.sequences
    if held is None:
        if any(is_member(layout, each) and not each.is_empty for each in archive.files):
            raise WriteError("cannot save edited sequences without their original sequence archive")

        return

    data = stored_data(archive)
    if data is None:
        return

    if data == held.opened_data:
        path = find_external_file(folder, layout.sequence_archive)
        if path is None or path.read_bytes() == data:
            return

    write_external_file(folder, layout.sequence_archive, data)
    if data is not held.data:
        _now_on_disk(archive, layout, data)


def _now_on_disk(archive: "SoundArchive", layout: Layout, data: bytes) -> None:
    held = layout.sequences
    assert held is not None
    contents = yaz0.decompress(data) if held.compressed else data
    written = rarc.read(contents)
    prefix = f"{layout.sequence_archive}/"
    files = {
        file.external_path: file
        for file in archive.files
        if file.external_path is not None and file.external_path.startswith(prefix)
    }
    held.data, held.rarc, held.files = data, written, []
    ids = {id(entry): file_id for file_id, entry in written.file_ids()}
    sequence_ids: dict[SoundFile, int] = {}
    for path, entry in written.walk():
        file = files.get(prefix + path)
        if file is not None:
            held.files.append((entry, file, file.snapshot()))
            sequence_ids[file] = ids[id(entry)]

    layout.sequence_ids = sequence_ids
