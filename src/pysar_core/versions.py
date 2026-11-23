"""Represent file versions and the features available in each one.

Version converts packed header values into comparable components. VersionRange has inclusive bounds.
Feature describes when a field appears or disappears. Family tags select feature rules but do not affect version
    ordering.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Self

from pysar_core.platform import Family, Platform

SHORT_VERSION_SIZE = 2
LONG_VERSION_SIZE = 4


@dataclass(frozen=True, order=True, slots=True)
class Version:
    """Compare version components while excluding the optional format-family tag."""

    major: int
    minor: int
    micro: int = 0
    fix: int = 0
    family: Family | None = field(default=None, compare=False)

    def __str__(self) -> str:
        parts = [self.major, self.minor, self.micro, self.fix]
        while len(parts) > 2 and parts[-1] == 0:
            parts.pop()

        return ".".join(str(part) for part in parts)

    @classmethod
    def from_u16(cls, raw: int) -> Self:
        """Decode the Wii's packed major and minor bytes."""
        major, minor = raw.to_bytes(SHORT_VERSION_SIZE, "big")
        return cls(major, minor)

    def to_u16(self) -> int:
        """Pack major and minor into two bytes. Nonzero micro or fix values raise ValueError."""
        if self.micro or self.fix:
            raise ValueError(f"cannot store version {str(self)!r} in a Wii two-byte version field")

        return int.from_bytes(bytes((self.major, self.minor)), "big")

    @classmethod
    def from_u32(cls, raw: int, family: Family | None = None) -> Self:
        """Decode four version components from most to least significant byte."""
        major, minor, micro, fix = raw.to_bytes(LONG_VERSION_SIZE, "big")
        return cls(major, minor, micro, fix, family=family)

    def of(self, family: Family) -> Self:
        """Return a version tagged with family. Reuse this object when the tag already matches."""
        return self if self.family is family else replace(self, family=family)

    def to_u32(self) -> int:
        """Pack four version components from most to least significant byte."""
        parts = (self.major, self.minor, self.micro, self.fix)
        return int.from_bytes(bytes(parts), "big")


@dataclass(frozen=True, slots=True)
class VersionRange:
    """Accept versions from oldest through newest with both endpoints included."""

    oldest: Version
    newest: Version

    def __contains__(self, version: object) -> bool:
        return isinstance(version, Version) and self.oldest <= version <= self.newest

    def __str__(self) -> str:
        if self.oldest == self.newest:
            return str(self.oldest)

        return f"{self.oldest} to {self.newest}"


def by_family(ranges: Mapping[Family, VersionRange]) -> dict[Family, VersionRange]:
    return {
        family: VersionRange(versions.oldest.of(family), versions.newest.of(family))
        for family, versions in ranges.items()
    }


Since = Version | Mapping[Family, Version]


@dataclass(frozen=True, slots=True)
class Feature:
    """Define an inclusive introduction and optional exclusive removal version.

    Family mappings allow different thresholds for each format. A family absent from since does not have the feature.
    """

    description: str
    since: Since | None = None
    dropped_in: Since | None = None

    def available_in(self, version: Version) -> bool:
        since = self._for(self.since, version)
        if since is not None and version < since:
            return False

        if isinstance(self.since, Mapping) and since is None:
            return False

        dropped_in = self._for(self.dropped_in, version)
        return dropped_in is None or version < dropped_in

    def since_in(self, version: Version) -> Version | None:
        since = self._for(self.since, version)
        if since is not None and version.family is not None:
            return since.of(version.family)

        return since

    def layout_with(self, version: Version, stored: bool) -> Version:
        since = self.since_in(version)
        if stored and since is not None:
            return max(version, since)

        return version

    def _for(self, value: Since | None, version: Version) -> Version | None:
        if not isinstance(value, Mapping):
            return value

        if version.family is None:
            raise TypeError(f"feature {self.description!r} requires a family tag on version {str(version)!r}")

        return value.get(version.family)


def by_platform(
    versions: Mapping[Family, VersionRange], *, switch: VersionRange | None = None
) -> dict[Platform, VersionRange]:
    """Map the 3DS, the Wii U and the Switch to the NintendoWare file versions their games read.

    versions gives the 3DS's and the Wii U's. The Switch shares the Wii U's family. Its games read switch, or the Wii
    U's versions when it's None.
    """
    tagged = by_family(versions)
    switch_versions = tagged[Family.CAFE] if switch is None else by_family({Family.CAFE: switch})[Family.CAFE]
    return {
        Platform.THREE_DS: tagged[Family.CTR],
        Platform.WII_U: tagged[Family.CAFE],
        Platform.SWITCH: switch_versions,
    }


def family_versions(versions: Mapping[Platform, VersionRange]) -> dict[Family, VersionRange]:
    """Return the versions each family's readers take from by_platform() versions: those of all its platforms."""
    wii_u, switch = versions[Platform.WII_U], versions[Platform.SWITCH]
    cafe = VersionRange(min(wii_u.oldest, switch.oldest), max(wii_u.newest, switch.newest))
    return {Family.CTR: versions[Platform.THREE_DS], Family.CAFE: cafe}
