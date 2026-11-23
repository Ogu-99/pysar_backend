"""Select archive adapters and version-specific playback settings.

Archive I/O and validation use archive_format() to find a family's adapter. This registry imports all adapters.
JAudio adapters also manage companion files beside an archive's root. Family-wide limits live in model.capabilities.
"""

from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from pysar_core.binary import Buffer, Parts
from pysar_core.errors import UnsupportedError
from pysar_core.formats import FileKind
from pysar_core.formats.support import platform_named, platform_support
from pysar_core.model import alto, jaudio1, jaudio2, nitro, nw, nw4r
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.files import SoundFile, StoredFile
from pysar_core.model.items import Group, GroupFile, SequenceSound, StreamSound
from pysar_core.model.jaudio_game.profiles import game_profile
from pysar_core.platform import Family, Platform
from pysar_core.rendering.systems import SOUND_SYSTEMS, SWITCH, SoundSystem
from pysar_core.sequence.commands import Command
from pysar_core.versions import Version, VersionRange

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive
    from pysar_core.sequence.jaiseq.dialect import JaiDialect
    from pysar_core.sequence.languages import Language


class ArchiveFormat(Protocol):
    """Hooks shared by archive adapters. Unsupported operations raise UnsupportedError or return empty results."""

    def load(self, archive: "SoundArchive", data: Buffer, *, tolerant: bool = False) -> None: ...

    def save_parts(self, archive: "SoundArchive", *, reuse_file_block: bool = True) -> Parts: ...

    def supports(self, version: Version) -> bool: ...

    def file_versions(self, version: Version) -> Mapping[FileKind, VersionRange | None]: ...

    def stores(self, version: Version, kind: type, name: str) -> bool: ...

    def plays(self, version: Version, kind: type, name: str) -> bool: ...

    def played_value(self, archive: "SoundArchive", item: object, name: str) -> Any: ...

    def unstored_settings(self, archive: "SoundArchive") -> Iterator[tuple[object, str]]: ...

    def dropped_settings(self, archive: "SoundArchive") -> Iterator[tuple[object, str]]: ...

    def ignored_settings(self, archive: "SoundArchive") -> Iterator[tuple[object, str]]: ...

    def retarget(self, archive: "SoundArchive", old: Version, new: Version) -> None: ...

    def replace_with_waves(self, archive: "SoundArchive", file: SoundFile, data: bytes, waves: bytes) -> None: ...

    def files_in_group_file(
        self, archive: "SoundArchive", data: Buffer
    ) -> list[tuple[StoredFile, bytes | memoryview]]: ...

    def group_of_group_file(self, archive: "SoundArchive", data: Buffer) -> Group | None: ...

    def unattached_groups(self, archive: "SoundArchive") -> list[Group]: ...

    def attach_group_file(self, archive: "SoundArchive", data: Buffer, path: str) -> Group | None: ...

    def group_file_data(self, archive: "SoundArchive", group: Group) -> bytes: ...

    def files_cut_off(self, archive: "SoundArchive") -> list[StoredFile]: ...

    def files_after_cut(self, archive: "SoundArchive") -> list[GroupFile]: ...

    def root_in(self, folder: Path) -> Path | None: ...

    def attach_companions(self, archive: "SoundArchive") -> None: ...

    def stream_pans(self, archive: "SoundArchive", sound: StreamSound) -> list[float] | None: ...

    def player_settings(self, archive: "SoundArchive", sound: SequenceSound) -> dict[str, Any]: ...


ARCHIVE_FORMATS: Mapping[Family, ArchiveFormat] = {
    Family.ALTO: alto,
    Family.NITRO: nitro,
    Family.NW4R: nw4r,
    Family.CTR: nw,
    Family.CAFE: nw,
    Family.JAUDIO1: jaudio1,
    Family.JAUDIO2: jaudio2,
}


def root_in(folder: Path) -> Path | None:
    """Search family adapters in registry order. Return None if none recognizes an archive root."""
    for module in ARCHIVE_FORMATS.values():
        found = module.root_in(folder)
        if found is not None:
            return found

    return None


def attach_companions(archive: "SoundArchive") -> None:
    """Load companion data into an archive opened from disk."""
    archive_format(archive.family, archive.platform).attach_companions(archive)


# JAudio sequences share companion containers. Saving each external file separately would break their layout.
COMPANION_WRITERS: Mapping[Family, Callable[["SoundArchive", Path], None]] = {
    Family.JAUDIO1: jaudio1.write_companions,
    Family.JAUDIO2: jaudio2.write_companions,
}


def write_companions(archive: "SoundArchive", folder: Path) -> bool:
    """Write family-specific companion containers into the destination folder.

    Returns:
        False if the caller must write external files individually. True if the family writer handled them.
    """
    writer = COMPANION_WRITERS.get(archive.family)
    if writer is None:
        return False

    writer(archive, folder)
    return True


def archive_format(family: Family, platform: Platform) -> ArchiveFormat:
    """Select the adapter for a supported family and platform.

    Raises:
        UnsupportedError: If the family or platform cannot open sound archives.
    """
    module = ARCHIVE_FORMATS.get(family)
    if module is None or not platform_support(family, platform).archives:
        raise UnsupportedError(f"unsupported sound archives for {platform_named(family, platform)!r}")

    return module


def player_settings(archive: "SoundArchive", sound: SequenceSound) -> dict[str, Any]:
    """Return player options not represented by the sound's own settings.

    Keys match the family's sequence player arguments. JAudio2 uses these for tracks muted before playback starts.
    """
    module = archive_format(archive.family, archive.platform)
    return module.player_settings(archive, sound)


def played_value(archive: "SoundArchive", item: object, name: str) -> Any:
    """Apply the archive version's playback defaults to an item's setting.

    Ignored settings use a fixed value. JAudio games may also override library defaults through their profiles.
    """
    module = archive_format(archive.family, archive.platform)
    return module.played_value(archive, item, name)


def stores(archive: "SoundArchive", kind: type, name: str) -> bool:
    """Require both family-wide support and support in this archive version."""
    if not capabilities_of(archive).stores(kind, name):
        return False

    module = archive_format(archive.family, archive.platform)
    return module.stores(archive.version, kind, name)


def plays(archive: "SoundArchive", kind: type, name: str) -> bool:
    """Require a stored setting that the archive version's player does not ignore."""
    if not stores(archive, kind, name):
        return False

    module = archive_format(archive.family, archive.platform)
    return module.plays(archive.version, kind, name)


def sequence_dialect(archive: "SoundArchive") -> "JaiDialect | None":
    """Select the game's JaiSeq dialect. Return None for other sequence languages.

    A JAudio1 game profile can override its family's default dialect.
    """
    from pysar_core.model.jaudio1.layout import layout_of
    from pysar_core.sequence.jaiseq import JAUDIO2

    if archive.family is Family.JAUDIO1:
        return jaudio1.dialect_of(layout_of(archive))

    return JAUDIO2 if archive.family is Family.JAUDIO2 else None


def language_of_archive(archive: "SoundArchive") -> "Language[Any]":
    """Use the game's JaiSeq dialect when available. Otherwise use the family's sequence language."""
    from pysar_core.sequence.jaiseq.language import JaiSeqLanguage
    from pysar_core.sequence.languages import language_for_dialect, language_of

    dialect = sequence_dialect(archive)
    if dialect is None:
        return language_of(archive.family)

    found: JaiSeqLanguage = language_for_dialect(dialect)
    return found


def is_se_engine(archive: "SoundArchive", sound: SequenceSound) -> bool:
    """Identify the JAudio1 sound-effect engine listed among music sequences.

    The engine needs game commands and does not play sound on its own.
    """
    return archive.family is Family.JAUDIO1 and jaudio1.is_se_engine(archive, sound)


def decoded_code(archive: "SoundArchive", sound: SequenceSound) -> tuple[Any, list[int]] | None:
    """Decode sequences that need information from the archive's sound table.

    Returns:
        The parsed sequence and command offsets for a JAudio1 sound-effect engine. None uses normal format decoding.
    """
    if archive.family is not Family.JAUDIO1:
        return None

    return jaudio1.decoded_code(archive, sound)


def se_code(archive: "SoundArchive", sound: SequenceSound) -> tuple[Any, Command] | None:
    """Locate a JAudio1 sound effect inside its shared engine.

    Returns:
        The engine sequence and the effect's first command. None means the sound has its own sequence.
    """
    if archive.family is not Family.JAUDIO1:
        return None

    return jaudio1.se_code(archive, sound)


def sound_system(archive: "SoundArchive") -> SoundSystem:
    """Apply game-specific mixer gains and oscillator release behavior to the family's sound system.

    Switch archives of the Wii U's family play at the Switch's mixing rate.
    """
    system = SOUND_SYSTEMS[archive.family]
    if archive.family is Family.CAFE and archive.platform is Platform.SWITCH:
        system = SWITCH
    game = game_profile(archive)
    if game is None:
        return system

    input_gain = system.input_gain if game.input_gain is None else game.input_gain
    output_gain = system.output_gain if game.output_gain is None else game.output_gain
    return replace(system, input_gain=input_gain, output_gain=output_gain, oscillator_stop_release=game.stop_release)
