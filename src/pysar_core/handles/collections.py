"""Navigate archive item lists and add items with their required files.

Archive properties expose these collections. Indexing accepts a name or a numeric ID. Iteration snapshots the item
list so edits cannot skip entries. Creation methods group their model changes into one undoable edit.
"""

import fnmatch
from collections.abc import Iterator, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Generic, TypeVar

from pysar_core.codec.audio import Audio
from pysar_core.convert.archive import import_soundfont, midi_sequence
from pysar_core.convert.encoding import Loop, SampleFormat, sample_format_code
from pysar_core.errors import ArgumentError, NotFoundError
from pysar_core.filesystem import FileSource, read_file
from pysar_core.formats.nw.grp import LoadFlag
from pysar_core.handles.banks import Bank
from pysar_core.handles.groups import Group, SoundSet
from pysar_core.handles.items import ArchiveFile, Item, Player
from pysar_core.handles.sounds import SequenceSound, Sound, StreamSound, WaveSound
from pysar_core.handles.waves import WaveArchive
from pysar_core.handles.wrapping import unwrap, wrap
from pysar_core.model import bank_edits, file_imports, group_loads, sequence_files, stream_edits, wave_sound_edits
from pysar_core.model import items as model_items
from pysar_core.model.new_files import new_wave_archive
from pysar_core.model.sound_sets import new_sound_set
from pysar_core.quality import Quality

if TYPE_CHECKING:
    from pysar_core.handles.archive import Archive

H = TypeVar("H", bound=Item[Any])


class Items(Generic[H]):
    """Look up typed item handles by name or index. Iteration snapshots the list."""

    def __init__(self, archive: "Archive", name: str) -> None:
        self.archive = archive

        self.name = name

    def __len__(self) -> int:
        return len(self._items())

    def __iter__(self) -> Iterator[H]:
        # Edits during iteration must not skip items that move to an earlier index.
        for item in list(self._items()):
            yield self._wrap(item)

    def __getitem__(self, key: int | str) -> H:
        items = self._items()
        if isinstance(key, int):
            count = len(items)
            if not -count <= key < count:
                kind = self.name.removesuffix("s").replace("_", " ")
                raise NotFoundError(f"no {kind} at index {key!r}, collection has {count} items")

            return self._wrap(items[key])

        found = self.archive.model.named_in(self.name, key)
        if found is None:
            raise NotFoundError(f"no item named {key!r} in archive {self.name}")

        return self._wrap(found)

    def __contains__(self, other: object) -> bool:
        target = unwrap(other)
        if isinstance(target, str):
            return self.archive.model.named_in(self.name, target) is not None

        return any(item is target for item in self._items())

    def named(self, pattern: str) -> list[H]:
        """Match item names against a case-sensitive shell pattern."""
        return [
            self._wrap(item)
            for item in self._items()
            if item.name is not None and fnmatch.fnmatchcase(item.name, pattern)
        ]

    def add_item(self, item: Any, *, index: int | None = None) -> H:
        """Add an existing model item and return its handle.

        Referenced items must already belong to this archive. None for index appends the item.
        """
        added = unwrap(item)
        if model_items.list_name(type(added)) != self.name:
            raise ArgumentError(f"cannot add {type(added).__name__!r} to archive {self.name}")

        self.archive.model.add(added, index)
        return self._wrap(added)

    def _items(self) -> list[Any]:
        items: list[Any] = getattr(self.archive.model, self.name)
        return items

    def _wrap(self, item: object) -> H:
        handle: H = wrap(self.archive, item)
        return handle

    def __repr__(self) -> str:
        return f"<{self.name} of {self.archive!r}, {len(self)}>"


class Sounds(Items[Sound[Any]]):
    def of_kind(self, kind: type[Sound[Any]]) -> list[Sound[Any]]:
        return [each for each in self if isinstance(each, kind)]

    def add_wave(
        self,
        name: str | None,
        source: Audio | FileSource,
        *,
        player: Player | None,
        groups: Sequence[Group] = (),
        wave_archive: WaveArchive | None = None,
        index: int | None = None,
        loop: Loop = True,
        sample_format: SampleFormat | int | None = None,
        quality: Quality = Quality.CONSOLE,
        settings: Mapping[str, Any] | None = None,
    ) -> WaveSound:
        """Add a wave sound and its required files as one edit.

        Args:
            wave_archive: Destination for the samples. None creates one where the target format needs it.
            settings: Additional sound settings applied in the same edit.
        """
        model = self.archive.model
        sound = model_items.WaveSound(name=name, file=None, player=unwrap(player))
        handle = WaveSound(self.archive, sound)
        with model.history.edit(f"Add {model_items.describe(sound)}"):
            wave_sound_edits.add_wave_sound(
                model,
                sound,
                source,
                wave_archive=unwrap(wave_archive),
                index=index,
                loop=loop,
                sample_format=sample_format,
                quality=quality,
                groups=[group.item for group in groups],
            )
            if settings:
                handle.edit(**settings)

        return handle

    def add_stream(
        self,
        name: str | None,
        source: Audio | FileSource | None = None,
        *,
        player: Player | None,
        file: str | None = None,
        path: str | None = None,
        index: int | None = None,
        loop: Loop = True,
        sample_format: SampleFormat | int | None = None,
        quality: Quality = Quality.CONSOLE,
        settings: Mapping[str, Any] | None = None,
    ) -> StreamSound:
        """Add a stream sound from audio or an existing stream path.

        Args:
            file: Existing stream path relative to the archive. Mutually exclusive with source.
            path: Destination for encoded audio. None uses the archive's stream folder.
            settings: Additional sound settings applied in the same edit.
        """
        supplied = [name for name, value in (("source", source), ("file", file)) if value is not None]
        if len(supplied) != 1:
            raise ArgumentError(f"expected one stream source, got arguments {supplied!r}")

        model = self.archive.model
        sound = model_items.StreamSound(name=name, file=None, player=unwrap(player))
        handle = StreamSound(self.archive, sound)
        with model.history.edit(f"Add {model_items.describe(sound)}"):
            if file is not None:
                model.add(sound, index)
                where = self.archive.external_files
                stream_edits.use_stream_file(model, sound, file, directory=where)
            elif source is not None:
                stream_edits.add_stream_sound(
                    model,
                    sound,
                    source,
                    path=path,
                    index=index,
                    loop=loop,
                    sample_format=sample_format,
                    quality=quality,
                )

            if settings:
                handle.edit(**settings)

        return handle

    def add_sequence(
        self,
        name: str | None,
        *,
        player: Player | None,
        banks: Sequence[Bank | None] = (),
        mml: str | None = None,
        midi: FileSource | None = None,
        file: FileSource | None = None,
        start: str | None = None,
        index: int | None = None,
        settings: Mapping[str, Any] | None = None,
    ) -> SequenceSound:
        """Add a sequence sound from exactly one supplied source.

        Args:
            start: Entry label. None uses the first label.
            banks: Program banks in the order used by the sequence.
            settings: Additional sound settings applied in the same edit.
        """
        model = self.archive.model
        supplied = [name for name, value in (("mml", mml), ("midi", midi), ("file", file)) if value is not None]
        if len(supplied) != 1:
            raise ArgumentError(f"expected one sequence source, got arguments {supplied!r}")

        played = [None if bank is None else bank.item for bank in banks]
        sound = model_items.SequenceSound(name=name, file=None, player=unwrap(player))
        sound.banks = played
        handle = SequenceSound(self.archive, sound)
        with model.history.edit(f"Add {model_items.describe(sound)}"):
            if file is not None:
                read, _ = read_file(file)
                sequence_files.add_sequence_sound_file(model, sound, read, start, index)
            else:
                if mml is not None:
                    sequence = sequence_files.mml_sequence(model, mml)
                else:
                    assert midi is not None
                    sequence = midi_sequence(model, read_file(midi)[0])

                sequence_files.add_sequence_sound(model, sound, sequence, start, index)

            if settings:
                handle.edit(**settings)

        return handle


class Banks(Items[Bank]):
    def add(
        self,
        name: str | None,
        *,
        soundfont: FileSource | None = None,
        index: int | None = None,
        sample_format: SampleFormat | int | None = None,
        closely: bool = False,
    ) -> Bank:
        """Add an empty bank or import instruments from DLS or SoundFont data."""
        model = self.archive.model
        with model.history.edit(_adding("bank", name)):
            bank = bank_edits.add_bank(model, name, index)
            if soundfont is not None:
                read, _ = read_file(soundfont)
                import_soundfont(model, bank, read, sample_format=sample_format_code(sample_format), closely=closely)

        return Bank(self.archive, bank)


class Players(Items[Player]):
    def add(
        self, name: str | None, *, playable_sound_count: int = 1, heap_size: int = 0, index: int | None = None
    ) -> Player:
        player = model_items.Player(name, playable_sound_count, heap_size)
        self.archive.model.add(player, index)
        return Player(self.archive, player)


class Groups(Items[Group]):
    def add(
        self,
        name: str | None,
        *,
        loads: Sequence[Item[Any] | tuple[Item[Any], LoadFlag]] = (),
        index: int | None = None,
    ) -> Group:
        """Create a group with the files needed by its loaded items.

        A tuple in loads restricts that item's loaded parts with a LoadFlag.
        """
        items = [(each[0].item, each[1]) if isinstance(each, tuple) else each.item for each in loads]
        group = group_loads.new_group(self.archive.model, name, items, index)
        return Group(self.archive, group)


class SoundSets(Items[SoundSet]):
    def add(self, name: str | None, sounds: Sequence[Sound[Any]], *, index: int | None = None) -> SoundSet:
        """Add a set covering consecutive sounds of one kind."""
        covered = [sound.item for sound in sounds]
        sound_set = new_sound_set(self.archive.model, name, covered, index)
        return SoundSet(self.archive, sound_set)


class WaveArchives(Items[WaveArchive]):
    def add(self, name: str | None, *, file: FileSource | None = None, index: int | None = None) -> WaveArchive:
        """Create an empty wave archive or import a wave archive file."""
        model = self.archive.model
        if file is None:
            with model.history.edit(_adding("wave archive", name)):
                wave_archive = new_wave_archive(model, name)
                if index is not None:
                    model.move(wave_archive, index)
        else:
            read, _ = read_file(file)
            wave_archive = file_imports.add_wave_archive(model, read, name=name, index=index)

        return WaveArchive(self.archive, wave_archive)


class Files(Items[ArchiveFile]):
    pass


def _adding(kind: str, name: str | None) -> str:
    return f"Add {kind} {name}" if name is not None else f"Add a {kind}"
