"""Read and write external Nintendo group containers.

Group files may be loose or stored inside a SARC. Opening attaches matching files through the family adapter.
Saving preserves unrelated SARC members and skips unchanged data.
"""

from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from pysar_core.binary import Buffer
from pysar_core.errors import FormatError
from pysar_core.filesystem import is_system_file
from pysar_core.formats import FileKind, sarc
from pysar_core.model.external_files import (
    find_external_directory,
    find_external_file,
    writable_parts,
    write_external_file,
)
from pysar_core.model.families import archive_format
from pysar_core.platform import ByteOrder

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

SARC_EXTENSION = ".sarc"
# Super Mario 3D World aligns group members to 128 bytes inside SARC containers.
GROUP_FILE_ALIGNMENT = 0x80


def attach_group_files(archive: "SoundArchive") -> None:
    """Attach matching external groups to an archive opened from disk.

    Unmatched valid groups are ignored. Malformed groups and SARC containers raise FormatError.
    """
    folder = archive.directory
    module = archive_format(archive.family, archive.platform)
    if folder is None or not module.unattached_groups(archive):
        return

    extension = FileKind.GROUP.extension(archive.family)
    for name, data in group_files_in(folder, extension):
        try:
            module.attach_group_file(archive, data, name)
        except FormatError as error:
            raise FormatError(f"cannot read group file {name!r}") from error


def write_group_files(archive: "SoundArchive", folder: Path) -> None:
    """Write changed external group data while preserving unrelated container members."""
    module = archive_format(archive.family, archive.platform)
    for group in archive.groups:
        if group.external_path is not None:
            data = module.group_file_data(archive, group)
            byte_order = archive.platform.byte_order
            _write_group_file(folder, group.external_path, data, byte_order)


def group_files_in(folder: Path, extension: str) -> Iterator[tuple[str, Buffer]]:
    """Yield relative paths and group data from the folder tree.

    Paths inside SARC files include the container name. Extension matching is case-insensitive.
    """
    extension = extension.lower()
    for path in _files_ending_in(folder, extension):
        yield path.relative_to(folder).as_posix(), path.read_bytes()

    for path in _files_ending_in(folder, SARC_EXTENSION):
        where = path.relative_to(folder).as_posix()
        try:
            packed = sarc.read(path.read_bytes())
        except FormatError as error:
            raise FormatError(f"cannot read SARC container {where!r}") from error

        for file in packed.files:
            if file.name is not None and file.name.lower().endswith(extension):
                yield f"{where}/{file.name}", file.data


def _files_ending_in(folder: Path, extension: str) -> list[Path]:
    return sorted(
        path
        for path in folder.rglob("*")
        if path.name.lower().endswith(extension) and not is_system_file(path.name) and path.is_file()
    )


def _write_group_file(folder: Path, stored_path: str, data: bytes, byte_order: ByteOrder) -> None:
    found = _sarc_on_path(folder, writable_parts(stored_path))
    if found is None:
        write_external_file(folder, stored_path, data)
        return

    where, pack, name = found
    packed = sarc.Sarc(byte_order=byte_order)
    if pack is not None:
        try:
            packed = sarc.read(pack.read_bytes())
        except FormatError as error:
            raise FormatError(f"cannot read SARC container {where!r}") from error

    file = packed.find(name)
    if file is None:
        packed.files.append(sarc.SarcFile(name, data, GROUP_FILE_ALIGNMENT))
    elif bytes(file.data) == data:
        return
    else:
        file.data = data

    write_external_file(folder, where, sarc.write(packed))


def _sarc_on_path(folder: Path, parts: list[str]) -> tuple[str, Path | None, str] | None:
    for count in range(1, len(parts)):
        where = "/".join(parts[:count])
        if find_external_directory(folder, where) is not None:
            continue

        pack = find_external_file(folder, where)
        if pack is None and not where.lower().endswith(SARC_EXTENSION):
            continue

        return where, pack, "/".join(parts[count:])

    return None
