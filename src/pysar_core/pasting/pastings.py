"""Carry the inputs and results of sound conversion between archives.

Pasting records selections already resolved by paste_sound(). Conversion modules return Pasted with the new sound and
notes about audible differences. Handles replace the model sound with its public wrapper.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Generic, TypeVar

from pysar_core.filesystem import StrPath
from pysar_core.kind_changes.new_sounds import Encoding
from pysar_core.model import SoundArchive
from pysar_core.model.external_files import ExternalFiles
from pysar_core.model.items import Group, Player, Sound
from pysar_core.pasting.track_mapping import StreamTracks

P = TypeVar("P")


@dataclass(slots=True)
class Pasted(Generic[P]):
    """Return the pasted sound and notes about playback differences."""

    sound: P
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class Pasting:
    """Resolved settings for rebuilding one sound in a target archive.

    Args:
        directory: Source external-file lookup. None uses the source archive's paths.
        kind: Replacement playback kind. None keeps the source kind.
        stream_tracks: Sequence-track groups for separate stereo tracks. None combines all tracks.
    """

    source: SoundArchive
    old: Sound
    target: SoundArchive
    player: Player
    groups: Sequence[Group]
    index: int | None
    directory: ExternalFiles | StrPath | None
    encoding: Encoding
    kind: type[Sound] | None = None
    stream_tracks: StreamTracks | None = None

    @property
    def new_kind(self) -> type[Sound]:
        return type(self.old) if self.kind is None else self.kind

    @property
    def same_kind(self) -> bool:
        return self.new_kind is type(self.old)
