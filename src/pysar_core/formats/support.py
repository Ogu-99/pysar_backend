"""Describe available sound formats and output versions by platform.

Target selects versions and byte order for archive creation or conversion. Format catalogs connect file kinds to
their supported families. File recognition belongs to detection. The Switch shares the Wii U's NintendoWare family but
reads newer versions, so a format reports the versions of each platform (FileFormat.versions_on()).
"""

from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType, ModuleType
from typing import Any, Self

from pysar_core.binary import Buffer
from pysar_core.errors import ArgumentError, UnsupportedError
from pysar_core.formats import FileKind, bars, bwav
from pysar_core.formats.jaudio import aaf, afc, aw, baa, bms, bsc, ibnk0, ibnks, wsys
from pysar_core.formats.jaudio import strm as ast
from pysar_core.formats.jaudio.common import VERSIONS as JAUDIO_VERSIONS
from pysar_core.formats.nitro import sbnk, sdat, ssar, sseq, strm, swar, swav
from pysar_core.formats.nw import bnk, grp, sar, seq, stm, stp, war, wav, wsd
from pysar_core.formats.nw4r import rasd, rbnk, rsar, rseq, rstm, rwar, rwav, rwsd
from pysar_core.platform import Family, Platform
from pysar_core.versions import Version, VersionRange


@dataclass(frozen=True, slots=True)
class FileFormat:
    family: Family
    platforms: frozenset[Platform]
    kind: FileKind
    versions: VersionRange
    read: Callable[[Buffer], Any]
    write: Callable[[Any], bytes]
    # None when every platform reads the same versions
    platform_versions: Mapping[Platform, VersionRange] | None = None

    @property
    def magic(self) -> str:
        return self.kind.magic(self.family)

    def versions_on(self, platform: Platform) -> VersionRange:
        """Return the versions the platform's games read. versions covers those of every platform."""
        if self.platform_versions is None:
            return self.versions

        return self.platform_versions[platform]


def _own_formats(
    family: Family, platform: Platform, modules: Mapping[FileKind, ModuleType]
) -> dict[FileKind, FileFormat]:
    return {
        kind: FileFormat(family, frozenset({platform}), kind, module.VERSIONS, module.read, module.write)
        for kind, module in modules.items()
    }


def _nw_formats(
    family: Family, platforms: Collection[Platform], modules: Mapping[FileKind, ModuleType]
) -> dict[FileKind, FileFormat]:
    supported = frozenset(platforms)
    return {
        kind: FileFormat(
            family,
            supported,
            kind,
            module.VERSIONS[family],
            module.read,
            module.write,
            {platform: module.PLATFORM_VERSIONS[platform] for platform in supported},
        )
        for kind, module in modules.items()
    }


def _jaudio_formats(
    family: Family, platforms: Collection[Platform], modules: Mapping[FileKind, ModuleType]
) -> dict[FileKind, FileFormat]:
    return {
        kind: FileFormat(family, frozenset(platforms), kind, JAUDIO_VERSIONS, module.read, module.write)
        for kind, module in modules.items()
    }


_NW_MODULES = {
    FileKind.SOUND_ARCHIVE: sar,
    FileKind.STREAM: stm,
    FileKind.STREAM_PREFETCH: stp,
    FileKind.WAVE: wav,
    FileKind.WAVE_ARCHIVE: war,
    FileKind.WAVE_SOUND: wsd,
    FileKind.BANK: bnk,
    FileKind.SEQUENCE: seq,
    FileKind.GROUP: grp,
}

FORMATS: Mapping[Family, Mapping[FileKind, FileFormat]] = {
    Family.ALTO: {
        kind: FileFormat(
            Family.ALTO,
            frozenset({Platform.SWITCH, Platform.SWITCH_2}),
            kind,
            VersionRange(version.of(Family.ALTO), version.of(Family.ALTO)),
            module.read,
            module.write,
        )
        for kind, module, version in (
            (FileKind.STREAM, bwav, Version(1, 0)),
            (FileKind.SOUND_ARCHIVE, bars, Version(1, 2)),
        )
    },
    Family.NITRO: _own_formats(
        Family.NITRO,
        Platform.DS,
        {
            FileKind.SOUND_ARCHIVE: sdat,
            FileKind.SEQUENCE: sseq,
            FileKind.SEQUENCE_ARCHIVE: ssar,
            FileKind.BANK: sbnk,
            FileKind.WAVE_ARCHIVE: swar,
            FileKind.WAVE: swav,
            FileKind.STREAM: strm,
        },
    ),
    Family.NW4R: _own_formats(
        Family.NW4R,
        Platform.WII,
        {
            FileKind.SOUND_ARCHIVE: rsar,
            FileKind.STREAM: rstm,
            FileKind.WAVE: rwav,
            FileKind.WAVE_ARCHIVE: rwar,
            FileKind.WAVE_SOUND: rwsd,
            FileKind.BANK: rbnk,
            FileKind.SEQUENCE: rseq,
            FileKind.ANIM_SOUND: rasd,
        },
    ),
    Family.CTR: _nw_formats(Family.CTR, {Platform.THREE_DS}, _NW_MODULES),
    Family.JAUDIO1: _jaudio_formats(
        Family.JAUDIO1,
        {Platform.GAMECUBE},
        {
            FileKind.SOUND_ARCHIVE: aaf,
            FileKind.STREAM: afc,
            FileKind.BANK: ibnk0,
            FileKind.WAVE_SYSTEM: wsys,
            FileKind.WAVE_ARCHIVE: aw,
            FileKind.SEQUENCE: bms,
        },
    ),
    Family.JAUDIO2: _jaudio_formats(
        Family.JAUDIO2,
        {Platform.WII, Platform.GAMECUBE},
        {
            FileKind.SOUND_ARCHIVE: baa,
            FileKind.STREAM: ast,
            FileKind.BANK: ibnks,
            FileKind.WAVE_SYSTEM: wsys,
            FileKind.WAVE_ARCHIVE: aw,
            FileKind.SEQUENCE: bms,
            FileKind.SEQUENCE_COLLECTION: bsc,
        },
    ),
    Family.CAFE: _nw_formats(Family.CAFE, {Platform.WII_U, Platform.SWITCH}, _NW_MODULES),
}


def _formats_of(family: Family, platform: Platform) -> Mapping[FileKind, FileFormat]:
    formats = FORMATS.get(family, {})
    return {kind: found for kind, found in formats.items() if platform in found.platforms}


def format_of(family: Family, platform: Platform, kind: FileKind) -> FileFormat:
    file_format = _formats_of(family, platform).get(kind)
    if file_format is None:
        files = files_named(family, platform, kind)
        raise UnsupportedError(f"unsupported file format {files!r}")

    return file_format


def platform_named(family: Family, platform: Platform) -> str:
    if family is platform.sdk_family:
        return platform.value

    return f"{platform.value} {family.display_name}"


def files_named(family: Family, platform: Platform, kind: FileKind) -> str:
    if family.letter is None:
        kind_name = kind.name.lower().replace("_", " ")
        return f"{platform_named(family, platform)} {kind_name} files"

    return f"{platform.value} {kind.extension(family)} files"


@dataclass(frozen=True, slots=True)
class PlatformSupport:
    family: Family
    platform: Platform
    versions: Mapping[FileKind, VersionRange]

    @property
    def archives(self) -> bool:
        return FileKind.SOUND_ARCHIVE in self.versions


def platform_support(family: Family, platform: Platform) -> PlatformSupport:
    formats = _formats_of(family, platform)
    versions = {kind: file_format.versions_on(platform) for kind, file_format in formats.items()}
    return PlatformSupport(family, platform, MappingProxyType(versions))


def platforms() -> Iterator[PlatformSupport]:
    for platform in Platform:
        for family in platform.families:
            if family in FORMATS:
                yield platform_support(family, platform)


@dataclass(frozen=True, slots=True, init=False)
class Target:
    platform: Platform
    versions: Mapping[FileKind, Version]
    family: Family

    def __init__(
        self, platform: Platform, versions: Mapping[FileKind, Version] | None = None, family: Family | None = None
    ) -> None:
        object.__setattr__(self, "platform", platform)

        frozen = MappingProxyType(dict(versions or {}))
        object.__setattr__(self, "versions", frozen)
        object.__setattr__(self, "family", _family_on(platform, family))

    @classmethod
    def newest(cls, platform: Platform, family: Family | None = None) -> Self:
        family = _family_on(platform, family)
        support = platform_support(family, platform)
        versions = {kind: found.newest for kind, found in support.versions.items()}
        return cls(platform, versions, family)

    def version(self, kind: FileKind) -> Version:
        version = self.versions.get(kind)
        if version is None:
            version = format_of(self.family, self.platform, kind).versions_on(self.platform).newest

        return version.of(self.family)

    def with_version(self, kind: FileKind, version: Version) -> Self:
        return replace(self, versions={**self.versions, kind: version})


def _family_on(platform: Platform, family: Family | None) -> Family:
    if family is None:
        family = platform.sdk_family
        if family is None:
            raise ArgumentError(f"name the family of {platform.value} targets")

    if platform not in family.platforms:
        files = f"{family.display_name} files"
        raise ArgumentError(f"platform {platform.value!r} has no {files}")

    return family
