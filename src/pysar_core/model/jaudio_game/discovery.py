"""Find JAudio archive roots and companion files in extracted game folders.

Both model adapters use root_in() to locate a BAA or AAF. FolderIndex searches nearby files without assuming a
game-specific directory layout. Unreadable candidates are skipped during discovery.

Root detection is cached by absolute path, file size and modification time. Changes that preserve both size and
timestamp will not invalidate the cache.
"""

import os
from collections.abc import Collection, Iterable
from functools import lru_cache
from pathlib import Path, PurePosixPath

from pysar_core.errors import PysarCoreError
from pysar_core.filesystem import is_system_file
from pysar_core.formats import rarc, yaz0
from pysar_core.formats.jaudio import aaf, baa
from pysar_core.model.external_files import path_parts
from pysar_core.platform import Family

AUDIO_FOLDER = "audiores"
# Prefer known root names when a directory contains several archive candidates.
KNOWN_ROOTS = ("SMR.szs", "Z2Sound.baa", "JaiInit.aaf", "mSound.aaf")
ROOT_SUFFIXES = (".szs", ".baa", ".aaf")
SEARCH_DEPTH = 2
HEAD_SIZE = 0x200
DECOMPRESSED_HEAD = 8
# AAF detection needs the whole file. Bound reads of unrelated files during folder scans.
LARGEST_AAF = 0x1000000
WORD = 4


def root_family(path: Path) -> Family | None:
    """Return None for missing or unreadable files and unrecognized roots."""
    try:
        path = path.resolve()
        status = path.stat()
    except OSError:
        return None

    return _sniff_root(str(path), status.st_size, status.st_mtime_ns)


@lru_cache(maxsize=512)
def _sniff_root(path: str, size: int, mtime_ns: int) -> Family | None:
    # The timestamp participates in the cache key even though parsing only needs the path and size.
    try:
        with open(path, "rb") as file:
            head = file.read(HEAD_SIZE)
            if _starts_baa(head):
                return Family.JAUDIO2

            if yaz0.is_yaz0(head):
                start = yaz0.decompress_start(head, DECOMPRESSED_HEAD)
                return Family.JAUDIO2 if _starts_baa(start) else None

            if size > LARGEST_AAF or not _could_be_aaf(head, size):
                return None

            data = head + file.read()
    except (OSError, PysarCoreError):
        return None

    return Family.JAUDIO1 if aaf.is_aaf(data) else None


def _starts_baa(head: bytes) -> bool:
    first = head[len(baa.MAGIC) : len(baa.MAGIC) + 4]
    return baa.is_baa(head) and (first in baa.COMMANDS or first == baa.END)


def _could_be_aaf(head: bytes, size: int) -> bool:
    words = [int.from_bytes(head[at : at + WORD], "big") for at in range(0, len(head) - WORD + 1, WORD)]
    position = 0
    while position < len(words):
        section_id = words[position]
        if section_id == aaf.END:
            return position > 0

        if section_id not in aaf.LIST_SECTIONS | aaf.SINGLE_SECTIONS:
            return False

        entries, position = _head_entries(words, position + 1, section_id)
        if not all(_inside(offset, length, size) for offset, length in entries):
            return False

    return position > 0


def _head_entries(words: list[int], position: int, section_id: int) -> tuple[list[tuple[int, int]], int]:
    entries = []
    pairs = section_id == aaf.SOUND_TABLE and len(words) > position + 2
    if pairs and words[position + 2] != aaf.END:
        found = words[position : position + 2 * aaf.SPLIT_TABLES]
        entries = list(zip(found[::2], found[1::2], strict=False))
        return entries, position + 2 * aaf.SPLIT_TABLES

    while position + 2 < len(words):
        if section_id in aaf.LIST_SECTIONS and words[position] == aaf.END:
            return entries, position + 1

        entries.append((words[position], words[position + 1]))
        position += 3
        if section_id in aaf.SINGLE_SECTIONS:
            return entries, position

    return entries, len(words)


def _inside(offset: int, length: int, size: int) -> bool:
    return offset > 0 and not offset % aaf.MIN_ALIGNMENT and offset + length <= size


def roots_in(folder: Path) -> list[tuple[Path, Family]]:
    """Search the folder itself before its AudioRes subfolder. Prefer known root names within either folder."""
    found = _roots_among(_files_in(folder))
    if found:
        return found

    for entry in _entries(folder):
        if entry.name.casefold() == AUDIO_FOLDER and entry.is_dir():
            found = _roots_among(_files_in(entry))
            if found:
                return found

    return []


def root_in(folder: Path, family: Family) -> Path | None:
    """Return the first root of the requested family, or None if discovery finds none."""
    return next((path for path, each in roots_in(folder) if each is family), None)


def _roots_among(files: list[Path]) -> list[tuple[Path, Family]]:
    known = [name.casefold() for name in KNOWN_ROOTS]
    found = [(path, root_family(path)) for path in files]
    roots = [(path, family) for path, family in found if family is not None]
    roots.sort(key=lambda root: (root[0].name.casefold() not in known, root[0].name))
    return roots


def _entries(folder: Path) -> list[Path]:
    try:
        return sorted(entry for entry in folder.iterdir() if not is_system_file(entry.name))
    except OSError:
        return []


def _files_in(folder: Path) -> list[Path]:
    return [entry for entry in _entries(folder) if entry.is_file()]


class FolderIndex:
    """Index nearby files by case-insensitive basename.

    paths contains relative POSIX paths in breadth-first order. The index is a snapshot and does not track later edits.

    Args:
        depth: Subdirectory levels to include. Zero includes only the root folder.
    """

    def __init__(self, folder: Path, depth: int = SEARCH_DEPTH) -> None:
        self.folder = folder
        self.paths: list[str] = []
        self._named: dict[str, list[str]] = {}
        level = [("", folder)]
        for _ in range(depth + 1):
            below: list[tuple[str, Path]] = []
            for prefix, directory in level:
                below += self._add(prefix, directory)

            level = below

    def _add(self, prefix: str, directory: Path) -> list[tuple[str, Path]]:
        folders = []
        try:
            entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
        except OSError:
            return []

        for entry in entries:
            if is_system_file(entry.name):
                continue

            path = f"{prefix}{entry.name}"
            try:
                if entry.is_dir():
                    folders.append((f"{path}/", Path(entry.path)))
                elif entry.is_file():
                    self.paths.append(path)
                    self._named.setdefault(entry.name.casefold(), []).append(path)
            except OSError:
                continue

        return folders

    def named(self, name: str) -> list[str]:
        """Return a copy of the case-insensitive basename matches in discovery order."""
        return list(self._named.get(name.casefold(), ()))


def locate(index: FolderIndex, stored: str) -> str | None:
    """Prefer matching parent-directory suffixes, then the shallowest path. Return None if the basename is absent."""
    parts = [part.casefold() for part in path_parts(stored)]
    if not parts:
        return None

    candidates = index.named(parts[-1])
    if not candidates:
        return None

    def shared(path: str) -> int:
        folders = [part.casefold() for part in path.split("/")[:-1]]
        count = 0
        for found, wanted in zip(reversed(folders), reversed(parts[:-1]), strict=False):
            if found != wanted:
                break

            count += 1

        return count

    return max(candidates, key=lambda path: (shared(path), -path.count("/")))


def relocated(index: FolderIndex, stored: str) -> str:
    """Keep the stored spelling if it still resolves to the discovered file."""
    found = locate(index, stored)
    if found is None:
        return stored

    exact = "/".join(part.casefold() for part in path_parts(stored))
    return stored if found.casefold() == exact else found


def sequence_rarc(index: FolderIndex, wanted: Collection[int], fallback: str) -> tuple[str, rarc.Rarc] | None:
    """Choose a companion archive by the sequence IDs it contains.

    Prefer fallback if it contains every requested ID. Otherwise, choose the candidate with the most matches.
    Return None if no candidate contains a requested ID. Unreadable candidates are skipped.
    """
    wanted = set(wanted)
    fallback_path = locate(index, fallback)
    if fallback_path is not None:
        found = _read_rarc(index.folder / fallback_path)
        if found is not None and wanted <= _ids_of(found):
            return fallback_path, found

    if not wanted:
        return None

    best: tuple[tuple[int, bool, bool, int], str, rarc.Rarc] | None = None
    for path in index.paths:
        found = _read_rarc(index.folder / path)
        covered = 0 if found is None else len(wanted & _ids_of(found))
        if found is None or not covered:
            continue

        named = "seq" in PurePosixPath(path).name.casefold()
        key = (covered, path == fallback_path, named, -path.count("/"))
        if best is None or key > best[0]:
            best = key, path, found

    return None if best is None else (best[1], best[2])


def _ids_of(archive: rarc.Rarc) -> set[int]:
    return {file_id for file_id, _ in archive.file_ids()}


def _read_rarc(path: Path) -> rarc.Rarc | None:
    try:
        with path.open("rb") as file:
            head = file.read(HEAD_SIZE)
            compressed = yaz0.is_yaz0(head)
            start = yaz0.decompress_start(head, len(rarc.MAGIC)) if compressed else head
            if not rarc.is_rarc(start):
                return None

            data = head + file.read()

        return rarc.read(yaz0.decompress(data) if compressed else data)
    except (OSError, PysarCoreError):
        return None


def stream_names(paths: Iterable[str]) -> list[str]:
    return [PurePosixPath("/".join(path_parts(path)) or path).name for path in paths]
