"""Share reference lookup and target selection between archive loaders.

lookup() validates file-table references and loaded_target() chooses the
versions used for new files from those already present. The remaining
functions supply family defaults for archives without companion files or
game-specific playback settings.
"""

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from pysar_core.errors import FormatError
from pysar_core.formats import FileKind
from pysar_core.formats.support import Target
from pysar_core.versions import Version, VersionRange

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive
    from pysar_core.model.items import SequenceSound, StreamSound

T = TypeVar("T")


def lookup(items: Sequence[T], index: int, what: str) -> T:
    """Resolve a stored index, raising FormatError for a missing item."""
    if not 0 <= index < len(items):
        raise FormatError(f"Cannot resolve {what} {index} in a table with {len(items)} entries.")

    return items[index]


def loaded_target(
    archive: "SoundArchive",
    version: Version,
    readable: Mapping[FileKind, VersionRange | None],
) -> Target:
    found: defaultdict[FileKind, Counter[Version]] = defaultdict(Counter)
    for file in [*archive.files, *archive.wave_archives]:
        detected = file.detected
        if detected is not None:
            found[detected.kind][detected.version] += 1

    versions = {kind: counts.most_common(1)[0][0] for kind, counts in found.items()}
    for kind, versions_read in readable.items():
        if kind not in versions and versions_read is not None:
            versions[kind] = versions_read.newest

    versions[FileKind.SOUND_ARCHIVE] = version
    return Target(archive.platform, versions, archive.family)


def root_in(folder: Path) -> None:
    return None


def stream_pans(archive: "SoundArchive", sound: "StreamSound") -> list[float] | None:
    return None


def player_settings(archive: "SoundArchive", sound: "SequenceSound") -> dict[str, Any]:
    return {}


def attach_companions(archive: "SoundArchive") -> None:
    ...
