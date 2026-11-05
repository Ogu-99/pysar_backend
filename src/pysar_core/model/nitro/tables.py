"""Assign Nitro table numbers while retaining unused slots.

Tables groups current model items by INFO table and resolves references by identity. SSAR entries follow archive sound
order. Their original gaps remain attached to surviving entries.
"""

import math
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from pysar_core.errors import WriteError
from pysar_core.model.items import SequenceSound, Sound, SoundSet, StreamSound, describe
from pysar_core.model.nitro.layout import Layout, layout_of

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


class Tables:
    """Current INFO tables with original gaps and identity-based reference numbers."""

    def __init__(self, archive: "SoundArchive", layout: Layout | None = None) -> None:
        self.archive = archive
        self.layout = layout_of(archive) if layout is None else layout
        self.sets: dict[int, SoundSet] = {}
        for sound_set in archive.sound_sets:
            for sound in sound_set.sounds:
                self.sets.setdefault(id(sound), sound_set)

        sounds = archive.sounds
        self._positions = {id(sound): index for index, sound in enumerate(sounds)}
        sequences = [each for each in sounds if isinstance(each, SequenceSound) and id(each) not in self.sets]
        streams = [each for each in sounds if isinstance(each, StreamSound)]
        players = [each for each in archive.players if each.stream_channels is None]
        stream_players = [each for each in archive.players if each.stream_channels is not None]
        self.tables: dict[str, list[object | None]] = {
            "sequences": self.table("sequences", sequences),
            "sequence_archives": self.table("sequence_archives", archive.sound_sets),
            "banks": self.table("banks", archive.banks),
            "wave_archives": self.table("wave_archives", archive.wave_archives),
            "players": self.table("players", players),
            "groups": self.table("groups", archive.groups),
            "stream_players": self.table("stream_players", stream_players),
            "streams": self.table("streams", streams),
        }
        self.numbers: dict[int, int] = {
            id(item): number for table in self.tables.values() for number, item in enumerate(table) if item is not None
        }

    def table(self, name: str, items: Sequence[object]) -> list[object | None]:
        return self.layout.table(name, items)

    def sequence_archive(self, sound_set: SoundSet) -> list[SequenceSound | None]:
        return archived_sounds(sound_set, self.layout, self._positions)

    def set_of(self, sound: Sound) -> SoundSet | None:
        return self.sets.get(id(sound))

    def number(self, item: object, user: object | None = None) -> int:
        """Resolve a table number or raise WriteError identifying the referring item."""
        number = self.numbers.get(id(item))
        if number is None:
            raise WriteError(
                f"cannot resolve {describe(item)} to an SDAT table number "
                f"for {describe(user) if user is not None else 'the archive'}"
            )

        return number

    def numbered(self, item: object) -> bool:
        return id(item) in self.numbers


def archived_sounds(sound_set: SoundSet, layout: Layout, positions: Mapping[int, int]) -> list[SequenceSound | None]:
    """Order sequence-archive entries by archive position and restore unused slots."""
    sounds = sorted(sound_set.sounds, key=lambda each: positions.get(id(each), math.inf))
    gaps = layout.archive_gaps.get(sound_set)
    table = gaps.table(sounds) if gaps is not None else list(sounds)
    return [each if isinstance(each, SequenceSound) else None for each in table]


def archive_index(archive: "SoundArchive", sound: Sound) -> int | None:
    """Find a sound's SSAR entry number including preceding unused slots."""
    for sound_set in archive.sound_sets:
        if any(each is sound for each in sound_set.sounds):
            positions = {id(each): index for index, each in enumerate(archive.sounds)}
            table = archived_sounds(sound_set, layout_of(archive), positions)
            return next(index for index, each in enumerate(table) if each is sound)

    return None


def archive_indexes(archive: "SoundArchive") -> dict[int, int]:
    """Map sound identities to SSAR entry numbers. The first set wins in an invalid overlapping model."""
    positions = {id(each): index for index, each in enumerate(archive.sounds)}
    layout = layout_of(archive)
    indexes: dict[int, int] = {}
    for sound_set in archive.sound_sets:
        table = archived_sounds(sound_set, layout, positions)
        for index, each in enumerate(table):
            if each is not None:
                indexes.setdefault(id(each), index)

    return indexes
