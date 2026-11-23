"""Write archive roots after their companion files.

save_archive() updates the archive path and saved-history marker only after all writes succeed. A failed write can
leave earlier companion writes on disk. Active history edits must finish before saving. Alto collections save their
changed files into a mod folder at path instead.

External files with data in memory are written to the destination folder. Save As leaves the others where they are and
keeps searching the previous folder for them. That matches a mod folder layered over the game's files.
"""

from pathlib import Path
from typing import TYPE_CHECKING

from pysar_core.errors import EditError
from pysar_core.filesystem import StrPath, save_file
from pysar_core.model.external_files import write_external_file
from pysar_core.model.families import write_companions
from pysar_core.model.group_files import write_group_files
from pysar_core.platform import Family

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


def save_archive(archive: "SoundArchive", path: StrPath) -> None:
    if archive.history.editing:
        raise EditError("cannot save during an active archive edit")

    if archive.family is Family.ALTO:
        from pysar_core.game_audio.alto.standalone import save

        save(archive, path)
        return

    destination = Path(path)
    folder = destination.parent
    external_folders = archive.external_folders
    if archive.directory is not None:
        previous = archive.directory.resolve()
        current = folder.resolve()
        if previous != current:
            external_folders = [
                previous,
                *[directory for directory in external_folders if directory not in (previous, current)],
            ]

    parts = archive.to_parts()
    if not write_companions(archive, folder):
        for file in [*archive.files, *archive.wave_archives]:
            if file.external_path is not None and not file.is_empty:
                write_external_file(folder, file.external_path, file.data)

    write_group_files(archive, folder)
    save_file(destination, *parts.parts)
    archive.path = destination
    archive.external_folders = external_folders
    archive.history.mark_saved()
