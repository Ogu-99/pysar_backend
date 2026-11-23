"""Read file sources and save binary output while preserving filesystem links.

read_file() accepts a path or an in-memory buffer. save_file() normally replaces the destination through a temporary
file in the same directory. Symlinks resolve to their targets. Hard-linked files are overwritten in place.
"""

import contextlib
import errno
import os
import secrets
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path

from pysar_core.binary import Buffer

StrPath = str | os.PathLike[str]
FileSource = StrPath | bytes | bytearray


@dataclass(frozen=True, slots=True)
class ContainedPath:
    container: Path
    name: str


# Files other systems leave in copied folders, never game data: macOS AppleDouble files (._name) and folder metadata
_SYSTEM_FILES = frozenset({".ds_store", "thumbs.db", "desktop.ini"})


def is_system_file(name: str) -> bool:
    """Whether a file name is an operating system's metadata, like macOS's ._SeData.bfsar. Folder scans skip these."""
    return name.startswith("._") or name.lower() in _SYSTEM_FILES


def read_file(source: FileSource) -> tuple[bytes, Path | None]:
    if isinstance(source, bytes | bytearray):
        return bytes(source), None

    path = Path(source)
    return path.read_bytes(), path


def save_file(path: StrPath, *parts: Buffer) -> None:
    """Write and sync binary segments. Replacement preserves existing permissions.

    Hard-linked destinations retain their inode. Their overwrite is not atomic.
    """
    target = Path(os.path.realpath(path))
    if target.exists():
        if not os.access(target, os.W_OK):
            raise PermissionError(errno.EACCES, "file is read-only", str(target))

        if target.stat().st_nlink > 1:
            _overwrite(target, parts)
            return

    _replace(target, parts)


def _overwrite(target: Path, parts: tuple[Buffer, ...]) -> None:
    with open(target, "r+b") as file:
        file.truncate(0)
        file.writelines(parts)
        file.flush()
        os.fsync(file.fileno())


def _replace(target: Path, parts: tuple[Buffer, ...]) -> None:
    descriptor, temporary = _create_temporary(target)
    try:
        with open(descriptor, "wb") as file:
            file.writelines(parts)
            file.flush()
            os.fsync(file.fileno())

        if target.exists():
            shutil.copymode(target, temporary)

        os.replace(temporary, target)
    except BaseException:
        with contextlib.suppress(OSError):
            # Windows requires write permission before removing the temporary file.
            os.chmod(temporary, stat.S_IWRITE)
            os.unlink(temporary)

        raise


def _create_temporary(target: Path) -> tuple[int, Path]:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    while True:
        candidate = target.with_name(f".{target.name}.{secrets.token_hex(4)}.tmp")
        with contextlib.suppress(FileExistsError):
            return os.open(candidate, flags, 0o666), candidate
