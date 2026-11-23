"""Read optional JAudio game tables from an Info folder.

read_folder() discovers RARC files and returns a GameTables snapshot. Tables are decoded on demand and cached.
Unreadable optional files are skipped. Callers must treat returned parsed tables as read-only.
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TypeVar

from pysar_core.errors import PysarCoreError
from pysar_core.filesystem import is_system_file
from pysar_core.formats import bcsv, rarc, yaz0
from pysar_core.formats.jaudio import cit, melodies
from pysar_core.formats.jaudio import remix as remix_format

ARCHIVE_SUFFIX = ".arc"
TABLE_SUFFIXES = (".bcsv", ".tbl")
CHORD_SUFFIX = ".cit"
MELODY_TABLE_SUFFIX = ".bmt"
MELODY_CODE_SUFFIX = ".bme"
REMIX_SUFFIX = ".brs"
# Bound both stored files and their declared decompressed size during optional discovery.
LARGEST_FILE = 0x1000000

_T = TypeVar("_T")


@dataclass(slots=True)
class InfoFile:
    """A companion-file snapshot with lazily decoded RARC members. Invalid archives expose no members."""

    path: str
    data: bytes
    _members: dict[str, rarc.RarcFile] | None = None
    _file_ids: dict[int, str] = field(default_factory=dict)

    @property
    def stem(self) -> str:
        return PurePosixPath(self.path).stem

    @property
    def members(self) -> dict[str, rarc.RarcFile]:
        if self._members is None:
            self._members = {}
            data = self.data
            try:
                archive = rarc.read(yaz0.decompress(data) if yaz0.is_yaz0(data) else data)
            except PysarCoreError:
                return self._members

            paths = {id(member): name for name, member in archive.walk()}
            self._members = dict(archive.walk())
            for file_id, member in archive.file_ids():
                self._file_ids[file_id] = paths[id(member)]

        return self._members

    @property
    def file_ids(self) -> dict[int, str]:
        _ = self.members
        return self._file_ids


@dataclass(slots=True)
class Melodies:
    table: melodies.MelodyTable | None
    code: melodies.MelodyCode | None


class GameTables:
    """Decode optional tables once per snapshot. Callers must not mutate returned tables or members."""

    def __init__(self, files: list[InfoFile]) -> None:
        self.files = files
        self._tables: dict[str, bcsv.Bcsv | None] = {}
        self._chords: dict[int, cit.Cit | None] = {}
        self._melodies: Melodies | None = None
        # Empty means unread. A single None records a missing remix table.
        self._remix: list[remix_format.Brs | None] = []

    def table_names(self) -> list[str]:
        return sorted({name for name, _ in self._members(TABLE_SUFFIXES)})

    def table(self, name: str) -> bcsv.Bcsv | None:
        name = name.casefold()
        if name not in self._tables:
            found = None
            for stem, member in self._members(TABLE_SUFFIXES, name):
                if stem.casefold() == name:
                    found = _read(bcsv.read, member)
                    break

            self._tables[name] = found

        return self._tables[name]

    def chord_files(self) -> dict[int, str]:
        for file in self.files:
            found = {
                file_id: PurePosixPath(path).name
                for file_id, path in file.file_ids.items()
                if path.casefold().endswith(CHORD_SUFFIX)
            }
            if found:
                return found

        return {}

    def chords(self, file_id: int) -> cit.Cit | None:
        if file_id not in self._chords:
            found = None
            for file in self.files:
                path = file.file_ids.get(file_id)
                if path is not None and path.casefold().endswith(CHORD_SUFFIX):
                    found = _read(cit.read, file.members[path])
                    break

            self._chords[file_id] = found

        return self._chords[file_id]

    def melodies(self) -> Melodies:
        if self._melodies is None:
            table = next(self._read_all(MELODY_TABLE_SUFFIX, melodies.read_table), None)
            code = next(self._read_all(MELODY_CODE_SUFFIX, melodies.read_code), None)
            self._melodies = Melodies(table, code)

        return self._melodies

    def remix(self) -> remix_format.Brs | None:
        if not self._remix:
            found = self._read_all(REMIX_SUFFIX, remix_format.read)
            self._remix.append(next(found, None))

        return self._remix[0]

    def _members(self, suffixes: tuple[str, ...], name: str = "") -> Iterator[tuple[str, rarc.RarcFile]]:
        wanted = name.casefold()
        files = sorted(self.files, key=lambda file: file.stem.casefold() != wanted)
        for file in files:
            for path, member in file.members.items():
                if path.casefold().endswith(suffixes):
                    yield PurePosixPath(path).stem, member

    def _read_all(self, suffix: str, reader: Callable[[bytes], _T]) -> Iterator[_T]:
        for _, member in self._members((suffix,)):
            found = _read(reader, member)
            if found is not None:
                yield found


def _read(reader: Callable[[bytes], _T], member: rarc.RarcFile) -> _T | None:
    try:
        return reader(member.contents())
    except (PysarCoreError, ValueError):
        return None


def read_folder(root: Path, folder: str) -> GameTables | None:
    """Find an Info folder without case sensitivity and snapshot its recognized archives.

    Returns:
        None when the folder is absent or contains no readable candidate files.
    """
    found = _child(root, folder)
    if found is None:
        return None

    files = []
    for path in sorted(found.iterdir(), key=lambda each: each.name.casefold()):
        if path.suffix.casefold() != ARCHIVE_SUFFIX or is_system_file(path.name) or not path.is_file():
            continue

        file = _info_file(path, f"{found.name}/{path.name}")
        if file is not None:
            files.append(file)

    return GameTables(files) if files else None


def _child(root: Path, name: str) -> Path | None:
    try:
        children = list(root.iterdir())
    except OSError:
        return None

    for child in children:
        if child.name.casefold() == name.casefold() and child.is_dir():
            return child

    return None


def _info_file(path: Path, relative: str) -> InfoFile | None:
    try:
        if path.stat().st_size > LARGEST_FILE:
            return None

        data = path.read_bytes()
        head = data
        if yaz0.is_yaz0(data):
            if yaz0.decompressed_size(data) > LARGEST_FILE:
                return None

            head = yaz0.decompress_start(data, len(rarc.MAGIC))
    except (OSError, PysarCoreError):
        return None

    return InfoFile(relative, data) if rarc.is_rarc(head) else None


def info_files(tables: GameTables) -> list[tuple[str, bytes]]:
    return [(file.path, file.data) for file in tables.files]
