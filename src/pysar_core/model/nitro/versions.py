from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, Any

from pysar_core.errors import UnsupportedError
from pysar_core.formats import FileKind
from pysar_core.formats.kinds import NITRO_STEMS
from pysar_core.formats.nitro import sdat
from pysar_core.model.nitro.storing import unstorable
from pysar_core.versions import Version, VersionRange

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


def supports(version: Version) -> bool:
    return version in sdat.VERSIONS


def file_versions(version: Version) -> Mapping[FileKind, VersionRange | None]:
    return {
        kind: sdat.VERSIONS
        for kind in NITRO_STEMS
        if kind is not FileKind.SOUND_ARCHIVE
    }


def stores(version: Version, kind: type, name: str) -> bool:
    """Apply family-wide limits separately. Versions omit no settings."""
    return True


def plays(version: Version, kind: type, name: str) -> bool:
    """Versions play all stored settings. Check family limits separately."""
    return True


def played_value(archive: "SoundArchive", item: object, name: str) -> Any:
    return getattr(item, name)


def unstored_settings(archive: "SoundArchive") -> Iterator[tuple[object, str]]:
    """Yield SDAT representability problems in every supported version."""
    return unstorable(archive)


def dropped_settings(archive: "SoundArchive") -> Iterator[tuple[object, str]]:
    return iter(())


def ignored_settings(archive: "SoundArchive") -> Iterator[tuple[object, str]]:
    return iter(())


def retarget(archive: "SoundArchive", old: Version, new: Version) -> None:
    if new != old:
        raise UnsupportedError(f"cannot retarget DS archive from {str(old)!r} to {str(new)!r}")
