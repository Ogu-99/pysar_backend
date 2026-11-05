"""Open container members as retained application objects.

Container indexing wraps archive models and retains newly opened files for saving. Previously retained models keep
their identity. sound_archive() opens a named member or selects the container's only sound archive.
"""

from pysar_core import containers
from pysar_core.errors import ArgumentError, FormatError, NotFoundError, UnsupportedError
from pysar_core.filesystem import FileSource
from pysar_core.handles.archive import Archive
from pysar_core.handles.files import File
from pysar_core.model.archive import SoundArchive
from pysar_core.model.loose_files import LooseFile


class Container(containers.Container):
    """Retain opened members for serialization with their container.

    Indexing reuses previously retained objects. A retained LooseFile remains the same model instead of being copied
    into a File wrapper.
    """

    def open(self, name: str) -> "SoundArchive | File | Container":
        """Open a member without retaining it. Archive members remain SoundArchive models."""
        opened = super().open(name)
        return File.of(opened) if isinstance(opened, LooseFile) else opened

    def __getitem__(self, name: str) -> Archive | LooseFile | containers.Container:
        """Open and retain a member or return its previously retained object."""
        kept = self.kept(name)
        if isinstance(kept, Archive | LooseFile | containers.Container):
            return kept

        opened = self.open(name) if kept is None else kept
        handle: Archive | File | containers.Container
        if isinstance(opened, File | containers.Container):
            handle = opened
        elif isinstance(opened, SoundArchive):
            handle = Archive(opened)
        else:
            raise UnsupportedError(
                f"retained member {name!r} has unsupported type {type(opened).__name__!r}. Use kept() to access it"
            )

        self.keep(name, handle)
        return handle

    def sound_archive(self, name: str | None = None) -> Archive:
        """Open an archive member and retain its edits for saving.

        Args:
            name: Member name. None requires exactly one sound archive in the container.
        """
        if name is None:
            name = self._only_sound_archive()

        opened = self[name]
        if not isinstance(opened, Archive):
            raise FormatError(f"member {name!r} is not a sound archive, got {type(opened).__name__!r}")

        return opened

    def _only_sound_archive(self) -> str:
        names = self.sound_archives
        if not names:
            raise NotFoundError(f"container {self.kind.value!r} has no sound archive")

        if len(names) > 1:
            raise ArgumentError(f"container {self.kind.value!r} has {len(names)} sound archives. Pass a member name")

        return names[0]


def open_container(source: FileSource) -> Container:
    return Container.read(source)
