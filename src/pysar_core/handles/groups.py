"""Edit group loads and sound-set membership through handles.

Group methods update the files required by loaded items. SoundSet methods maintain consecutive sound ranges on newer
platforms. DS sound sets represent sequence archives. All mutations use the archive's undo history.
"""

from collections.abc import Sequence
from typing import Any

from pysar_core.formats.nw.grp import LoadFlag
from pysar_core.handles.items import ArchiveFile, Item
from pysar_core.handles.sounds import Sound
from pysar_core.handles.waves import WaveArchive
from pysar_core.handles.wrapping import Part, Setting, handles, register
from pysar_core.model import group_loads, sound_sets
from pysar_core.model import items as model_items


class Group(Item[model_items.Group]):
    __slots__ = ()
    name = Setting[str | None]()
    external_path = Setting[str | None]()
    linked = Setting[bool]()
    stored = Setting[bool]()

    @property
    def items(self) -> tuple[Part, ...]:
        """Return stored file entries and their per-group copies as editable parts."""
        items: tuple[Part, ...] = self._setting("items")
        return items

    @items.setter
    def items(self, items: Sequence[model_items.GroupItem | Part]) -> None:
        self.edit(items=items)

    @property
    def loads(self) -> tuple[Part, ...]:
        """Return source item references and their load flags as editable parts."""
        loads: tuple[Part, ...] = self._setting("loads")
        return loads

    @loads.setter
    def loads(self, loads: Sequence[model_items.GroupLoad | Part]) -> None:
        self.edit(loads=loads)

    @property
    def files(self) -> tuple[ArchiveFile | WaveArchive, ...]:
        return handles(self.archive, [entry.file for entry in self.item.items])

    @property
    def files_only_here(self) -> tuple[ArchiveFile | WaveArchive, ...]:
        """Return files that no other group stores."""
        return handles(self.archive, self.archive.model.files_only_in(self.item))

    @property
    def loaded(self) -> tuple[Item[Any], ...]:
        model = self.archive.model
        return handles(self.archive, group_loads.loaded_items(model, self.item))

    def load(self, item: Item[Any], parts: LoadFlag = LoadFlag.ALL) -> None:
        """Load the requested item parts and add their required files."""
        group_loads.load(self.archive.model, self.item, item.item, parts)

    def unload(self, item: Item[Any]) -> None:
        """Remove an item load and files needed only by that load."""
        group_loads.unload(self.archive.model, self.item, item.item)

    def add_file(self, file: Item[Any], index: int | None = None) -> None:
        self.archive.model.add_to_group(self.item, file.item, index)

    def remove_file(self, file: Item[Any]) -> None:
        self.archive.model.remove_from_group(self.item, file.item)


class SoundSet(Item[model_items.SoundSet]):
    """Expose a consecutive sound range or a DS sequence archive."""

    __slots__ = ()
    name = Setting[str | None]()
    sounds = Setting[Sequence[Sound[Any]]]()
    wave_archives = Setting[Sequence[WaveArchive]]()
    file = Setting[ArchiveFile | None]()

    def add_sound(self, sound: Item[Any]) -> None:
        """Extend the set with an immediately adjacent sound."""
        sound_sets.add_to_set(self.archive.model, self.item, sound.item)

    def remove_sound(self, sound: Item[Any]) -> None:
        """Remove the first or last sound from the set."""
        sound_sets.remove_from_set(self.archive.model, self.item, sound.item)


register(model_items.Group, Group)
register(model_items.SoundSet, SoundSet)
