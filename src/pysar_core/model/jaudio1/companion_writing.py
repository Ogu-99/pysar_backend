"""Write changed JAudio1 companion files beside an AAF.

write_companions() compares serialized content with the original archive folder. Saving elsewhere produces a mod
overlay. Unchanged companions remain in the source folder and existing destination files are checked before reuse.
"""

import hashlib
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from pysar_core.binary import Buffer
from pysar_core.formats import FileKind
from pysar_core.model.external_files import find_external_file, write_external_file
from pysar_core.model.files import Serialized, StoredFile
from pysar_core.model.jaudio1.layout import OnDisk, layout_of
from pysar_core.model.jaudio1.saving import build

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


def write_companions(archive: "SoundArchive", folder: Path) -> None:
    """Write modified companions and retain the original comparison baseline.

    Args:
        folder: Destination for an overlay or an in-place save. Missing unchanged files are left in the source folder.

    Raises:
        OSError: If a write fails. Earlier companion writes may already have completed.
    """
    saved = build(archive)
    layout = layout_of(archive)
    serialized = Serialized()
    on_disk = None if layout is None else layout.on_disk
    writes: list[tuple[str, Buffer]] = []
    if saved.sequences is not None:
        packed_path, packed = saved.sequences
        known = None
        if on_disk is not None:
            known = on_disk.opened_sequences

        if _differs(folder, packed_path, packed, known):
            writes.append((packed_path, packed))

    for file in _held_companions(archive):
        assert file.external_path is not None
        if _changed(file, folder, on_disk, serialized):
            writes.append((file.external_path, serialized.data(file)))

    for path, data in writes:
        if on_disk is not None and folder.resolve() == on_disk.folder.resolve():
            _keep_original(archive, on_disk, path)

        write_external_file(folder, path, bytes(data))


def _held_companions(archive: "SoundArchive") -> Iterator[StoredFile]:
    for wave_archive in archive.wave_archives:
        if wave_archive.external_path is not None and not wave_archive.is_empty:
            yield wave_archive

    for file in archive.files:
        external = file.external_path is not None and not file.is_empty
        if external and file.kind is not FileKind.SEQUENCE:
            yield file


def _changed(file: StoredFile, folder: Path, on_disk: OnDisk | None, serialized: Serialized) -> bool:
    assert file.external_path is not None
    known = None
    if on_disk is not None:
        known = on_disk.opened.get(id(file))

    if known is not None and known[0] is file:
        if not file.matches_snapshot(known[1], serialized):
            return True

        return _differs_on_disk(folder, file.external_path, file)

    # Streams can load after opening. Keep their original digest before overwriting the source file.
    data = serialized.data(file)
    kept = None if on_disk is None else on_disk.originals.get(id(file))
    if kept is not None and kept[0] is file:
        original = kept[1]
        if original is None or original != _digest(data):
            return True

        return _differs_on_disk(folder, file.external_path, file)

    where = folder if on_disk is None else on_disk.folder
    found = find_external_file(where, file.external_path)
    if found is None or found.stat().st_size != len(data):
        return True

    if found.read_bytes() != bytes(data):
        return True

    return _differs_on_disk(folder, file.external_path, file)


def _keep_original(archive: "SoundArchive", on_disk: OnDisk, path: str) -> None:
    for file in archive.files:
        known = id(file) in on_disk.opened or id(file) in on_disk.originals
        if file.external_path != path or known:
            continue

        found = find_external_file(on_disk.folder, path)
        digest = None if found is None else _digest(found.read_bytes())
        on_disk.originals[id(file)] = file, digest


def _digest(data: Buffer) -> str:
    return hashlib.sha256(data).hexdigest()


def _differs(folder: Path, path: str, data: Buffer, known: Buffer | None) -> bool:
    if known is None or bytes(known) != bytes(data):
        return True

    found = find_external_file(folder, path)
    return found is not None and found.read_bytes() != bytes(data)


def _differs_on_disk(folder: Path, path: str, file: StoredFile) -> bool:
    found = find_external_file(folder, path)
    if found is None:
        return False

    return not file.has_data(found.read_bytes())
