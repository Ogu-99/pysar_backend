from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Self

from pysar_core.platform import Family

SHORT_VERSION_SIZE = 2  # on the Wii
LONG_VERSION_SIZE = 4


@dataclass(frozen=True, order=True, slots=True)
class Version:
    major: int
    minor: int
    micro: int = 0
    fix: int = 0
    family: Family | None = field(default=None, compare=False)

    def __str__(self) -> str:
        parts = [self.major, self.minor, self.micro, self.fix]
        # Versions are written with at least the major and minor version
        while len(parts) > 2 and parts[-1] == 0:
            parts.pop()

        return ".".join(str(part) for part in parts)

    @classmethod
    def from_u16(cls, raw: int) -> Self:
        """Decodes the Wii's 0xMMmm version field"""
        major, minor = raw.to_bytes(SHORT_VERSION_SIZE, "big")
        return cls(major, minor)

    def to_u16(self) -> int:
        """Encodes to 0xMMmm. Rejected when "micro" or "fix" values are nonzero."""
        if self.micro or self.fix:
            raise ValueError(f"Wii files can't store version {self}")

        return int.from_bytes(bytes((self.major, self.minor)), "big")

    @classmethod
    def from_u32(cls, raw: int, family: Family | None = None) -> Self:
        """Decodes a 0xMMmmrrff version field"""
        major, minor, micro, fix = raw.to_bytes(LONG_VERSION_SIZE, "big")
        return cls(major, minor, micro, fix, family=family)

    def of(self, family: Family) -> Self:
        """Attaches a family to this version"""
        return self if self.family is family else replace(self, family=family)

    def to_u32(self) -> int:
        """Encodes to 0xMMmmrrff"""
        parts = (self.major, self.minor, self.micro, self.fix)
        return int.from_bytes(bytes(parts), "big")


@dataclass(frozen=True, slots=True)
class VersionRange:
    """The versions of a format from oldest (inclusive) to newest (inclusive)"""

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


# The version a change came with
Since = Version | Mapping[Family, Version]


@dataclass(frozen=True, slots=True)
class Feature:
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
            raise TypeError(f"Whether files have {self.description} depends on the family of version {version}")

        return value.get(version.family)
