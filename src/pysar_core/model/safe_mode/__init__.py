"""Protect the game-facing contracts of original archive wave_contents.

SafeMode checks recorded history changes at the end of each edit. It preserves original item identities and the
interfaces game code uses. Added content remains editable. A rejected edit rolls back through History.

Undo and redo restore previously accepted states without another check. Direct attribute assignment bypasses the guard.
"""

import weakref
from typing import TYPE_CHECKING

from pysar_core.errors import ProtectedError
from pysar_core.model import wave_contents
from pysar_core.model.files import SoundFile, StoredFile, WaveArchive
from pysar_core.model.history import Step
from pysar_core.model.items import Item
from pysar_core.model.safe_mode.changes import Changes
from pysar_core.model.safe_mode.rules import refusal

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


class SafeMode:
    """A history guard that rejects changes to original game contracts."""

    def __init__(self, archive: "SoundArchive") -> None:
        # The archive keeps this guard through its history. A strong reference
        # back would leave a closed archive and its file bytes waiting for a
        # full collection.
        self._archive = weakref.ref(archive)
        self._changes: Changes | None = None

    @property
    def archive(self) -> "SoundArchive":
        archive = self._archive()
        assert archive is not None
        return archive

    def check(self, step: Step) -> None:
        if self._changes is None:
            self._changes = Changes(self.archive)

        self._changes.note(step)

    def finish(self) -> None:
        changes, self._changes = self._changes, None
        reason = None if changes is None else changes.refusal()
        if reason is not None:
            raise ProtectedError(refusal(reason))

    def abort(self) -> None:
        self._changes = None


def protected(archive: "SoundArchive", item: object) -> bool:
    """Whether safe mode protects this original item."""
    return archive.safe_mode and not archive.provenance.added(item)


def can_remove(archive: "SoundArchive", item: Item) -> bool:
    """Check whether safe mode permits removing this item.

    Removal must not shift original items or remove original group storage entries.
    """
    if not archive.safe_mode:
        return True

    marks = archive.provenance
    items: list[object] = list(archive.list_of(item))
    position = next(index for index, each in enumerate(items) if each is item)
    if not all(marks.added(each) for each in items[position:]):
        return False

    if not isinstance(item, StoredFile):
        return True

    return all(marks.added(group) or marks.added_group_item(group, item) for group in archive.groups_of(item))


def can_remove_wave(archive: "SoundArchive", wave_archive: WaveArchive, index: int, count: int) -> bool:
    """Check whether removing this wave would shift a protected wave index."""
    if not archive.safe_mode:
        return True

    later = set(range(index, count))
    return not later & wave_contents.game_waves(archive, wave_archive)


def can_remove_wave_sound_entry(archive: "SoundArchive", file: SoundFile, index: int, count: int) -> bool:
    """Check whether removing this entry would shift a protected entry index."""
    if not archive.safe_mode:
        return True

    later = set(range(index, count))
    return not later & wave_contents.game_entries(archive, file)
