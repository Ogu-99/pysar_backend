"""Keep an editor's open archives and shared previews.

Workspace reuses archives opened from the same path and tracks unsaved edits. It also supplies external-file search
paths and a preview cache. save_all() reports each failed save without discarding the other results.
"""

from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path

from pysar_core.errors import EditError, PysarCoreError, UnsupportedError
from pysar_core.filesystem import StrPath
from pysar_core.formats.support import Target, platform_named
from pysar_core.model import SoundArchive
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.external_files import ExternalFiles
from pysar_core.model.families import root_in
from pysar_core.model.items import Sound
from pysar_core.model.opening import open_archive
from pysar_core.platform import Platform
from pysar_core.playback.options import Variation
from pysar_core.playback.previews import DEFAULT_CACHE_BYTES, Preview, PreviewCache


@dataclass(slots=True)
class SaveReport:
    """Record successful saves and the error text for each failed save."""

    saved: list[SoundArchive] = field(default_factory=list)
    failed: list[tuple[SoundArchive, str]] = field(default_factory=list)


class Workspace:
    """Hold open archive models and their shared preview cache."""

    def __init__(
        self, *, safe_mode: bool = True, game_folder: StrPath | None = None, cache_bytes: int = DEFAULT_CACHE_BYTES
    ) -> None:
        self.safe_mode = safe_mode
        self.game_folder = None if game_folder is None else Path(game_folder)
        self.archives: list[SoundArchive] = []
        self.previews = PreviewCache(cache_bytes)

    def open(self, path: StrPath) -> SoundArchive:
        """Open an archive once and apply this workspace's safe-mode setting.

        Folders resolve to their archive root. DS ROMs resolve to their sound archive.
        """
        found = Path(path).resolve()
        root = root_in(found) if found.is_dir() else None
        resolved = root or found
        for archive in self.archives:
            if resolved in _files_of(archive):
                return archive

        archive = open_archive(resolved)
        archive.safe_mode = self.safe_mode
        self.archives.append(archive)
        return archive

    def new(self, target: Target | Platform) -> SoundArchive:
        """Create an unsaved archive when the target supports it."""
        archive = SoundArchive(target)
        if not capabilities_of(archive).makes_new:
            named = platform_named(archive.family, archive.platform)
            raise UnsupportedError(f"cannot create an empty {named!r} archive")

        archive.safe_mode = self.safe_mode
        self.archives.append(archive)
        return archive

    def close(self, archive: SoundArchive, *, discard: bool = False) -> None:
        """Remove an archive and release its cached previews.

        Args:
            discard: Allow closing an archive with unsaved edits.
        """
        if self.is_unsaved(archive) and not discard:
            raise EditError(f"archive {_name_of(archive)!r} has unsaved edits")

        self.archives.remove(archive)
        self.previews.forget(archive)

    def is_unsaved(self, archive: SoundArchive) -> bool:
        """Check for edits or an archive that has never been saved.

        An unchanged archive opened from a ROM already has a saved source.
        """
        never_saved = archive.path is None and archive.opened_from is None
        return never_saved or archive.history.is_modified

    def unsaved(self) -> list[SoundArchive]:
        return [archive for archive in self.archives if self.is_unsaved(archive)]

    def save(self, archive: SoundArchive, path: StrPath | None = None) -> None:
        """Save to the supplied path or the archive's existing path.

        Contained archives need an explicit path to save separately.
        """
        target = path if path is not None else archive.path
        if target is None and archive.opened_from is not None:
            raise EditError(f"archive {_name_of(archive)!r} is inside a container. Pass a path to save it separately")

        if target is None:
            raise EditError(f"archive {_name_of(archive)!r} has no destination. Pass a path to save()")

        archive.save(target)

    def save_all(self) -> SaveReport:
        """Save each unsaved archive and collect failures.

        Each save is independent. Unsaved archives without destination paths appear in the failed list.
        """
        report = SaveReport()
        for archive in self.unsaved():
            try:
                self.save(archive)
            except (PysarCoreError, OSError) as error:
                report.failed.append((archive, str(error)))
            else:
                report.saved.append(archive)

        return report

    def external_files(self, archive: SoundArchive) -> ExternalFiles:
        folders = [archive.directory, self.game_folder, *archive.external_folders]
        return ExternalFiles(*[folder for folder in folders if folder is not None])

    def preview(
        self,
        archive: SoundArchive,
        sound: Sound | str | int,
        tracks: Collection[int] | None = None,
        variation: Variation | None = None,
    ) -> Preview:
        """Share rendered audio for the selected sound and playback settings."""
        directory = self.external_files(archive)
        return self.previews.preview(archive, sound, directory=directory, tracks=tracks, variation=variation)


def _name_of(archive: SoundArchive) -> str:
    if archive.path is not None:
        return archive.path.name

    inside = archive.opened_from
    if inside is not None:
        return f"{inside.name} of {inside.container.name}"

    return "untitled"


def _files_of(archive: SoundArchive) -> list[Path]:
    files = [archive.path]
    if archive.opened_from is not None:
        files.append(archive.opened_from.container)

    return [file.resolve() for file in files if file is not None]
