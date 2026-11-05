"""Provide shared operations for archive item handles.

Item exposes undoable renaming and removal. It also supports reordering within the model's item lists. Specialized
handles build on it. ArchiveFile resolves stored or external bytes and preserves references when replacing contents.
"""

from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Generic, TypeVar

from pysar_core.errors import ArgumentError
from pysar_core.filesystem import StrPath, save_file
from pysar_core.formats import Detected
from pysar_core.handles.wrapping import Handle, Part, Setting, handles, register
from pysar_core.model import cleanup, file_imports, sources
from pysar_core.model import items as model_items
from pysar_core.model.files import SoundFile, StoredFile
from pysar_core.model.players import player_plays
from pysar_core.model.validation import Problem, validate
from pysar_core.pasting import suggested_groups
from pysar_core.pasting.jaudio_targets import fitting_players, is_jaudio

if TYPE_CHECKING:
    from pysar_core.handles.archive import Archive
    from pysar_core.handles.groups import Group
    from pysar_core.handles.sounds import Sound
    from pysar_core.handles.waves import WaveArchive

T = TypeVar("T", bound=model_items.Item)


class Item(Handle, Generic[T]):
    __slots__ = ()

    @property
    def item(self) -> T:
        item: T = self._target
        return item

    @property
    def users(self) -> "tuple[Item[Any], ...]":
        return handles(self.archive, self.archive.model.users(self.item))

    def rename(self, name: str | None) -> None:
        self.archive.model.rename(self.item, name)

    def move(
        self, index: int | None = None, *, after: "Item[Any] | None" = None, before: "Item[Any] | None" = None
    ) -> None:
        """Move this item within its collection as one edit.

        Supply exactly one of index or after or before. The new index also changes the ID used by the game.
        """
        supplied = [
            name for name, value in (("index", index), ("after", after), ("before", before)) if value is not None
        ]
        if len(supplied) != 1:
            raise ArgumentError(f"expected one move position, got arguments {supplied!r}")

        model = self.archive.model
        if index is None:
            items = model.list_of(self.item)
            others = [each for each in items if each is not self.item]
            neighbor = after if after is not None else before
            assert neighbor is not None
            position = next((i for i, item in enumerate(others) if item is neighbor.item), None)
            if position is None:
                raise ArgumentError(f"move neighbor {neighbor!r} is not another item in this collection")
            index = position + 1 if after is not None else position

        model.move(self.item, index)

    def remove(self, *, replace_with: "Item[T] | None" = None, with_unused: bool = False) -> None:
        """Remove this item as one undoable edit.

        Args:
            replace_with: Item to substitute in existing references. None leaves reference checks to the model.
            with_unused: Also remove dependencies that become unused after this item is removed.
        """
        model = self.archive.model
        with model.history.edit(f"Remove {model_items.describe(self.item)}"):
            if replace_with is not None:
                model.replace_references(self.item, replace_with.item)

            if with_unused:
                cleanup.remove_with_unused(model, self.item)
            else:
                model.remove(self.item)

    def unused_after_removing(self) -> Part:
        """Find dependencies that would become unused without removing anything."""
        model = self.archive.model
        return Part(self.archive, cleanup.unused_after_removing(model, self.item))

    def problems(self) -> list[Problem]:
        found = validate(self.archive.model)
        return [problem for problem in found if problem.item is self.item]


class Player(Item[model_items.Player]):
    __slots__ = ()
    name = Setting[str | None]()
    playable_sound_count = Setting[int]()
    heap_size = Setting[int]()
    channel_flags = Setting[int]()
    stream_channels = Setting[Sequence[int] | None]()

    @property
    def sounds(self) -> "tuple[Sound[Any], ...]":
        sounds = self.archive.model.sounds
        played = [sound for sound in sounds if sound.player is self.item]
        return handles(self.archive, played)

    def plays(self, kind: "type[model_items.Sound] | type[Sound[Any]]") -> bool:
        """Check whether this player supports the requested sound kind.

        DS stream players differ from sequence players. JAudio players represent sound-table categories.
        """
        played = kind if issubclass(kind, model_items.Sound) else kind.kind
        model = self.archive.model
        if is_jaudio(model):
            return any(each is self.item for each in fitting_players(model, played))

        return player_plays(model, self.item, played)

    def suggested_groups(self) -> "list[Group]":
        """Rank groups by how many of this player's sounds they store."""
        groups = suggested_groups(self.archive.model, self.item)
        return list(handles(self.archive, groups))


class ArchiveFile(Item[SoundFile]):
    __slots__ = ()
    external_path = Setting[str | None]()
    external_size = Setting[int]()

    @property
    def declared(self) -> Detected | None:
        """Return archive-provided metadata for files whose data has no header."""
        return self.item.declared

    @property
    def wave_archive(self) -> "WaveArchive | None":
        """Return the companion wave archive used by a Wii bank or wave sound file."""
        wave_archive: WaveArchive | None = self._setting("wave_archive")
        return wave_archive

    @wave_archive.setter
    def wave_archive(self, wave_archive: "WaveArchive | None") -> None:
        self.edit(wave_archive=wave_archive)

    @property
    def groups(self) -> "tuple[Group, ...]":
        return handles(self.archive, self.archive.model.groups_of(self.item))

    @property
    def data(self) -> bytes:
        """Serialize current contents or resolve an external file through the archive."""
        return stored_data(self.archive, self.item)

    def export(self, to: StrPath) -> list[Path]:
        save_file(to, self.data)
        return [Path(to)]

    def replace(self, data: bytes) -> None:
        """Replace file contents without detaching items that refer to the file."""
        model = self.archive.model
        users = model.users(self.item)
        playing = [user for user in users if isinstance(user, model_items.Sound | model_items.Bank)]
        if playing:
            file_imports.replace_file(model, playing[0], data)
        else:
            model.replace_file_data(self.item, data)

    def __repr__(self) -> str:
        file = self.item
        where = f" {file.external_path}" if file.external_path is not None else ""
        return f"<ArchiveFile {file.magic or 'of unknown data'}{where}>"


def stored_data(archive: "Archive", file: StoredFile) -> bytes:
    return sources.stored_file_data(archive.model, file, archive.external_files)


register(model_items.Player, Player)
register(SoundFile, ArchiveFile)
