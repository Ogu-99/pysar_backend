"""Rebuild the RARC that holds JAudio2 music sequences.

Existing members retain their names and compression flags. Original compressed bytes remain available after saving so
undo can restore them exactly.
"""

from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from pysar_core.errors import EditError, WriteError
from pysar_core.formats import FileKind, rarc, yaz0
from pysar_core.model.files import Serialized, SoundFile
from pysar_core.model.jaudio2.layout import Layout, layout_of
from pysar_core.model.jaudio2.loading import declared

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

# Empty RARCs use Galaxy conventions: Yaz0 members loaded into main memory.
NEW_FLAGS = rarc.FILE | rarc.COMPRESSED | rarc.YAZ0_COMPRESSED | rarc.LOAD_TO_MRAM
NEW_SUFFIX = ".szs"
KEPT_COMPRESSED = 64


@dataclass(slots=True)
class _SequenceEntry:
    entry: rarc.RarcFile
    file: SoundFile | None = None
    loaded: rarc.RarcFile | None = None
    snapshot: object = None


@dataclass(slots=True)
class _SequencePlan:
    rarc: rarc.Rarc
    entries: list[_SequenceEntry] = field(default_factory=list)
    ids: dict[int, int] = field(default_factory=dict)


def is_member(layout: Layout, file: SoundFile) -> bool:
    if file in layout.sequence_ids:
        return True

    return _path_inside(layout, file) is not None


def sequence_ids(archive: "SoundArchive") -> dict[int, int]:
    layout = layout_of(archive)
    if layout is None:
        return {}

    if layout.sequences is None:
        return {id(file): file_id for file, file_id in layout.sequence_ids.items() if file in archive.files}

    return _plan(archive, layout).ids


def stored_data(archive: "SoundArchive") -> bytes | None:
    """Build the sequence RARC or return None if no companion RARC was loaded."""
    layout = layout_of(archive)
    held = None if layout is None else layout.sequences
    if layout is None or held is None:
        return None

    planned = _plan(archive, layout)
    serialized = Serialized()
    for each in planned.entries:
        each.entry.data = _entry_data(layout, each, serialized)

    data = rarc.write(planned.rarc)
    if held.compressed:
        if data == yaz0.decompress(held.data):
            return held.data

        return yaz0.compress(data)

    return held.data if data == held.data else data


def new_sequence_file(archive: "SoundArchive", data: bytes, name: str) -> SoundFile:
    """Create a sequence file without adding it to the archive.

    Embedded sequences have no external path. RARC members inherit the archive path and default to a .szs suffix.
    """
    layout = layout_of(archive)
    if layout is None:
        raise EditError("cannot add a sequence without a loaded JAudio2 archive layout")

    if layout.static_sequences and layout.sequences is None:
        return SoundFile(data, declared=declared(FileKind.SEQUENCE, archive.platform))

    if PurePosixPath(name).suffix == "":
        name += NEW_SUFFIX

    if "/" in name or "\\" in name:
        raise EditError(f"cannot add sequence {name!r}: the name must not contain folders")

    path = f"{layout.sequence_archive}/{name}"
    taken = {file.external_path for file in archive.files}
    if path in taken:
        raise EditError(f"cannot add sequence {name!r}: its path is already used")

    kind = declared(FileKind.SEQUENCE, archive.platform)
    return SoundFile(data, external_path=path, declared=kind)


def _plan(archive: "SoundArchive", layout: Layout) -> _SequencePlan:
    held = layout.sequences
    assert held is not None
    files = set(map(id, archive.files))
    loaded = {id(member): (file, snapshot) for member, file, snapshot in held.files}
    planned = _SequencePlan(rarc.Rarc(synced_ids=held.rarc.synced_ids))
    planned.rarc.next_file_id = held.rarc.next_file_id
    planned.rarc.root = rarc.RarcFolder(held.rarc.root.name)
    folders = {"": planned.rarc.root}
    pending = [(iter(held.rarc.root.entries), planned.rarc.root, "")]
    while pending:
        entries, folder, path = pending[-1]
        for entry in entries:
            if isinstance(entry, rarc.RarcFolder):
                copied = rarc.RarcFolder(entry.name)
                child_path = f"{path}{entry.name}/"
                folder.entries.append(copied)
                folders[child_path] = copied
                pending.append((iter(entry.entries), copied, child_path))
                break

            found = loaded.get(id(entry))
            if found is not None and id(found[0]) not in files:
                continue

            kept = rarc.RarcFile(entry.name, entry.data, entry.flags, entry.file_id)
            folder.entries.append(kept)
            file, snapshot = found if found is not None else (None, None)
            planned.entries.append(_SequenceEntry(kept, file, entry, snapshot))

        else:
            pending.pop()

    _add_new(archive, layout, planned, folders)
    numbered = {id(file): number for number, file in planned.rarc.file_ids()}
    planned.ids = {id(each.file): numbered[id(each.entry)] for each in planned.entries if each.file is not None}
    return planned


def _add_new(
    archive: "SoundArchive", layout: Layout, planned: _SequencePlan, folders: dict[str, rarc.RarcFolder]
) -> None:
    held = layout.sequences
    assert held is not None
    members = {id(file) for _, file, _ in held.files}
    flags = next((entry.flags for _, entry in held.rarc.walk()), NEW_FLAGS)
    next_id = 1 + max((entry.file_id for _, entry in held.rarc.walk()), default=-1)
    explicit = planned.rarc.next_file_id
    if explicit is not None and not planned.rarc.synced_ids:
        next_id = max(explicit, next_id)
    for file in archive.files:
        inside = _path_inside(layout, file)
        if inside is None or id(file) in members:
            continue

        folder_path, _, name = inside.rpartition("/")
        folder = folders.get(f"{folder_path}/" if folder_path else "")
        if folder is None:
            raise WriteError(f"cannot save sequence {file.external_path!r}: RARC folder {folder_path!r} is missing")

        entry = rarc.RarcFile(name, b"", flags, next_id)
        next_id += 1
        folder.entries.append(entry)
        planned.entries.append(_SequenceEntry(entry, file))

    if explicit is not None and not planned.rarc.synced_ids:
        planned.rarc.next_file_id = max(explicit, next_id)


def _path_inside(layout: Layout, file: SoundFile) -> str | None:
    path = file.external_path
    prefix = f"{layout.sequence_archive}/"
    if path is None or not path.startswith(prefix) or len(path) == len(prefix):
        return None

    if file.kind is not FileKind.SEQUENCE:
        return None

    return path[len(prefix) :]


def _entry_data(layout: Layout, each: _SequenceEntry, serialized: Serialized) -> bytes:
    loaded, file = each.loaded, each.file
    if file is None:
        assert loaded is not None
        return bytes(loaded.data)

    if loaded is not None and file.matches_snapshot(each.snapshot, serialized):
        return bytes(loaded.data)

    # Undo can restore the opening snapshot after several saves. Keep its original compressed bytes.
    held = layout.sequences
    original = None if held is None else held.originals.get(id(file.snapshot()))
    if original is not None and original[0] is file.snapshot() and not file.is_loaded:
        return original[1]

    data = bytes(serialized.data(file))
    if not each.entry.flags & rarc.COMPRESSED:
        return data

    if not each.entry.flags & rarc.YAZ0_COMPRESSED:
        raise WriteError(f"cannot save edited sequence {each.entry.name!r} with unsupported Yay0 compression")

    return _compressed(layout, file, data)


def _compressed(layout: Layout, file: SoundFile, data: bytes) -> bytes:
    snapshot = file.snapshot()
    cache = layout.compressed_data
    found = cache.get(id(snapshot))
    if not file.is_loaded and found is not None and found[0] is snapshot:
        return found[1]

    compressed = yaz0.compress(data)
    if not file.is_loaded:
        cache[id(snapshot)] = (snapshot, compressed)
        while len(cache) > KEPT_COMPRESSED:
            del cache[next(iter(cache))]

    return compressed
