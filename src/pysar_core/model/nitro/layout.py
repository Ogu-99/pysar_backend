"""Preserve SDAT details that editable items do not represent.

Loading records gaps, generated names, file placement and unknown fields in
a Layout associated with the archive. Saving consults that original record
without mutating it, so undo and redo need no separate layout history.
Archives created in memory use an empty layout.
"""

import weakref
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from pysar_core.formats.nitro.sdat import FILE_ALIGNMENT, GroupItem
from pysar_core.formats.nw.grp import LoadFlag
from pysar_core.model.files import StoredFile
from pysar_core.model.items import Group, GroupLoad, SoundSet

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


@dataclass(slots=True)
class Gaps:
    """Keep unused slots before the next surviving loaded item.

    Removing an item removes its own slot. Its preceding gaps move to the next
    surviving item, or remain at the end when no later item survives.
    """

    entries: list[object | None]

    @classmethod
    def of(cls, entries: Sequence[object | None]) -> "Gaps | None":
        return cls(list(entries)) if any(each is None for each in entries) else None

    def table(self, items: Sequence[object]) -> list[object | None]:
        present = {id(item) for item in items}
        before: dict[int, int] = {}
        count = 0
        for entry in self.entries:
            if entry is None:
                count += 1
            elif id(entry) in present:
                before[id(entry)] = count
                count = 0

        table: list[object | None] = []
        for item in items:
            table += [None] * before.get(id(item), 0)
            table.append(item)

        return table + [None] * count


@dataclass(slots=True)
class Names:
    """Keep a SYMB table's original length while its INFO length is unchanged.

    Assigning names to previously omitted entries expands the SYMB table.
    """

    # INFO entry count when the archive was loaded.
    entries: int
    names: list[str | None]

    def stored(self, names: list[str | None]) -> list[str | None]:
        loaded = self.names
        if len(names) != self.entries:
            return names

        if len(loaded) < len(names):
            # Keep newly assigned names beyond the original table.
            if any(name is not None for name in names[len(loaded) :]):
                return names

            return names[: len(loaded)]

        return names + loaded[len(names) :]


@dataclass(slots=True)
class Layout:
    """Original layout metadata shared by all revisions of an archive."""

    # Keys match the SDAT INFO table names.
    gaps: dict[str, Gaps] = field(default_factory=dict)
    archive_gaps: dict[SoundSet, Gaps] = field(default_factory=dict)
    # Generated names are omitted from SYMB until explicitly changed.
    made_up_names: dict[object, str] = field(default_factory=dict)
    # Keys are INFO table names or sequence-archive SoundSets.
    names: dict[object, Names] = field(default_factory=dict)
    unnamed_sequences: set[SoundSet] = field(default_factory=set)
    # SYMB can include sequence-name tables after the last INFO entry.
    extra_sequence_names: list[list[str | None] | None] = field(default_factory=list)
    # None uses the order of first reference in INFO.
    file_order: list[StoredFile] | None = None
    # FAT may include trailing alignment bytes in each file size.
    file_alignment: int = FILE_ALIGNMENT
    padded_sizes: bool = False
    # Keep unknown group fields while the item and load mask remain unchanged.
    group_items: dict[GroupLoad, tuple[object, LoadFlag, GroupItem]] = field(
        default_factory=dict
    )
    # Ignored stream/wave flags and unused stream-player slots survive edits.
    unknown_flags: dict[object, int] = field(default_factory=dict)
    unused_channels: dict[object, tuple[int, ...]] = field(default_factory=dict)
    # FAT sizes by item, INFO/FAT byte totals, and group heap allocations.
    loaded_sizes: dict[object, int] = field(default_factory=dict)
    loaded_tables: tuple[int, int] | None = None
    loaded_groups: dict[Group, int] = field(default_factory=dict)

    def table(self, name: str, items: Sequence[object]) -> list[object | None]:
        gaps = self.gaps.get(name)
        return list(items) if gaps is None else gaps.table(items)


_layouts: "weakref.WeakKeyDictionary[SoundArchive, Layout]" = (
    weakref.WeakKeyDictionary()
)


def layout_of(archive: "SoundArchive") -> Layout:
    """Return the loaded layout, or a fresh empty layout for a new archive."""
    layout = _layouts.get(archive)
    return Layout() if layout is None else layout


def record_layout(archive: "SoundArchive", layout: Layout) -> None:
    _layouts[archive] = layout
