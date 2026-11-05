"""Preserve SDAT metadata outside the editable item model.

Layout retains original table gaps and symbol metadata alongside file placement. Saving consults this immutable baseline
across undo and redo. New archives use an empty layout. The archive association uses weak keys.
"""

import weakref
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from pysar_core.formats.nitro.sdat import FILE_ALIGNMENT, GroupItem
from pysar_core.formats.nw.grp import LoadFlag
from pysar_core.model.files import StoredFile, WaveArchive
from pysar_core.model.items import Group, GroupLoad, SoundSet

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


@dataclass(slots=True)
class Gaps:
    """Retain unused slots relative to the next surviving original item.

    Removing an item moves its preceding gaps to the next surviving item. Remaining gaps stay at the end.
    """

    entries: list[object | None]

    @classmethod
    def of(cls, entries: Sequence[object | None]) -> "Gaps | None":
        return cls(list(entries)) if any(each is None for each in entries) else None

    def table(self, items: Sequence[object]) -> list[object | None]:
        return [item for _, item in self._arranged(items)]

    def gap_positions(self, items: Sequence[object]) -> dict[int, int]:
        """Map current gap positions to their original INFO positions for preserving SYMB data."""
        return {
            position: original for position, (original, _) in enumerate(self._arranged(items)) if original is not None
        }

    def _arranged(self, items: Sequence[object]) -> list[tuple[int | None, object | None]]:
        present = {id(item) for item in items}
        before: dict[int, list[int]] = {}
        pending: list[int] = []
        for position, entry in enumerate(self.entries):
            if entry is None:
                pending.append(position)
            elif id(entry) in present:
                before[id(entry)] = pending
                pending = []

        table: list[tuple[int | None, object | None]] = []
        for item in items:
            table.extend((position, None) for position in before.get(id(item), ()))
            table.append((None, item))

        table.extend((position, None) for position in pending)
        return table


@dataclass(slots=True)
class Names:
    """Preserve a symbol table's original length while its INFO table length stays unchanged.

    Names assigned beyond a previously shorter symbol table cause it to expand.
    """

    entries: int
    names: list[str | None]

    def stored(self, names: list[str | None]) -> list[str | None]:
        loaded = self.names
        if len(names) != self.entries:
            return names

        if len(loaded) < len(names):
            if any(name is not None for name in names[len(loaded) :]):
                return names

            return names[: len(loaded)]

        return names + loaded[len(names) :]


@dataclass(slots=True)
class Layout:
    """Binary layout metadata retained across archive edits.

    Attributes:
        gaps: Original INFO tables with unused slots.
        names: Original SYMB data keyed by INFO table name or sequence-archive sound set.
        file_order: Original FAT order. None uses first-reference order from INFO.
        wave_file_ids: Original FAT IDs shared by distinct wave-archive items.
        padded_sizes: Whether FAT sizes include trailing file-alignment bytes.
        group_items: Original records reused only while the target and recognized load flags remain unchanged.
        loaded_tables: Original INFO and FAT byte sizes used by memory-growth diagnostics.
    """

    gaps: dict[str, Gaps] = field(default_factory=dict)
    archive_gaps: dict[SoundSet, Gaps] = field(default_factory=dict)

    generated_names: dict[object, tuple[str, str | None]] = field(default_factory=dict)

    names: dict[object, Names] = field(default_factory=dict)
    unnamed_sequences: set[SoundSet] = field(default_factory=set)

    extra_sequence_names: list[list[str | None] | None] = field(default_factory=list)
    unused_sequence_names: dict[int, list[str | None] | None] = field(default_factory=dict)

    file_order: list[StoredFile] | None = None
    wave_file_ids: dict[WaveArchive, int] = field(default_factory=dict)

    file_alignment: int = FILE_ALIGNMENT
    padded_sizes: bool = False

    group_items: dict[GroupLoad, tuple[object, LoadFlag, GroupItem]] = field(default_factory=dict)

    unknown_flags: dict[object, int] = field(default_factory=dict)
    unused_channels: dict[object, tuple[int, ...]] = field(default_factory=dict)

    loaded_sizes: dict[object, int] = field(default_factory=dict)
    loaded_tables: tuple[int, int] | None = None
    loaded_groups: dict[Group, int] = field(default_factory=dict)

    def table(self, name: str, items: Sequence[object]) -> list[object | None]:
        gaps = self.gaps.get(name)
        return list(items) if gaps is None else gaps.table(items)


_layouts: "weakref.WeakKeyDictionary[SoundArchive, Layout]" = weakref.WeakKeyDictionary()


def layout_of(archive: "SoundArchive") -> Layout:
    """Return the original layout or a fresh empty layout for an archive created in memory."""
    layout = _layouts.get(archive)
    return Layout() if layout is None else layout


def record_layout(archive: "SoundArchive", layout: Layout) -> None:
    _layouts[archive] = layout
