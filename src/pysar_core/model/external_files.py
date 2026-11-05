"""Locate and write files named by paths stored in sound archives.

ExternalFiles searches chosen files before its ordered folders. Lookups accept console separators and ignore case.
Writes preserve existing path spelling and stay inside the destination folder. Reads may follow parent paths from games.
"""

import re
from pathlib import Path

from pysar_core.errors import EditError
from pysar_core.filesystem import StrPath, save_file

_PATH_SEPARATORS = re.compile(r"[\\/]+")
_DRIVE_LETTER = re.compile(r"[A-Za-z]:")


class ExternalFiles:
    """Search chosen files before the archive's fallback folders.

    Args:
        folders: Search order for paths without a usable entry in picked.
    """

    def __init__(self, *folders: StrPath) -> None:
        self.folders = [Path(folder) for folder in folders]
        self.picked: dict[str, Path] = {}

    def find(self, stored_path: str) -> Path | None:
        """Return None when no chosen file or search folder contains the stored path."""
        picked = self.picked.get(stored_path)
        if picked is not None and picked.is_file():
            return picked

        for folder in self.folders:
            found = find_external_file(folder, stored_path)
            if found is not None:
                return found

        return None


def external_files(where: ExternalFiles | StrPath | None) -> ExternalFiles | None:
    if where is None or isinstance(where, ExternalFiles):
        return where

    return ExternalFiles(where)


def path_parts(stored_path: str) -> list[str]:
    """Interpret a game path relative to the extracted archive folder.

    Console drive letters and leading separators do not refer to the host filesystem root. Parent components remain.
    """
    parts = [part for part in _PATH_SEPARATORS.split(stored_path) if part not in ("", ".")]
    if parts and _DRIVE_LETTER.fullmatch(parts[0]):
        parts = parts[1:]

    return parts


def find_external_file(base_directory: Path, stored_path: str) -> Path | None:
    """Try exact spelling before a case-insensitive search. Return None when the file is absent."""
    parts = path_parts(stored_path)
    if not parts:
        return None

    base = base_directory.absolute()
    exact = base.joinpath(*parts)
    if exact.is_file():
        return exact

    return _search(base, parts)


def find_external_directory(base_directory: Path, stored_path: str) -> Path | None:
    """Resolve a directory without changing its spelling. Missing directories return None."""
    parts = path_parts(stored_path)
    return _search(base_directory.absolute(), parts, directory=True)


def write_external_file(base_directory: Path, stored_path: str, data: bytes) -> Path:
    """Write inside the destination folder without replacing identical files.

    Existing path casing is preserved. A successful write may create parent directories.

    Raises:
        EditError: If the stored path is empty or resolves outside base_directory.
    """
    parts = writable_parts(stored_path)
    path = find_external_file(base_directory, stored_path)
    if path is None:
        path = _new_file_path(base_directory.absolute(), parts)

    if not path.resolve().is_relative_to(base_directory.resolve()):
        raise EditError(f"external path {stored_path!r} resolves outside archive folder {str(base_directory)!r}")

    if path.is_file() and path.stat().st_size == len(data) and path.read_bytes() == data:
        return path

    path.parent.mkdir(parents=True, exist_ok=True)
    save_file(path, data)
    return path


def writable_parts(stored_path: str) -> list[str]:
    """Split a stored output path. Raise EditError for empty paths or parent traversal."""
    parts = path_parts(stored_path)
    if not parts:
        raise EditError(f"external path {stored_path!r} has no filename")
    if ".." in parts:
        raise EditError(f"external path {stored_path!r} contains a parent traversal")

    return parts


def _search(folder: Path, parts: list[str], *, directory: bool = False) -> Path | None:
    if not parts:
        found = folder.is_dir() if directory else folder.is_file()
        return folder if found else None

    part, rest = parts[0], parts[1:]
    if part == "..":
        return _search(folder.parent, rest, directory=directory)

    for candidate in _matches(folder, part):
        matched = _search(candidate, rest, directory=directory)
        if matched is not None:
            return matched

    return None


def _matches(directory: Path, name: str) -> list[Path]:
    try:
        entries = sorted(directory.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return []

    folded = name.casefold()
    matches = [entry for entry in entries if entry.name.casefold() == folded]
    matches.sort(key=lambda entry: entry.name != name)
    return matches


def _new_file_path(base_directory: Path, parts: list[str]) -> Path:
    for count in range(len(parts) - 1, 0, -1):
        directory = find_external_directory(base_directory, "/".join(parts[:count]))
        if directory is not None:
            return directory.joinpath(*parts[count:])

    return base_directory.joinpath(*parts)
