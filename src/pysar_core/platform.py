"""Identify console platforms and their sound format families.

Platform records hardware defaults and supported families. Family groups compatible binary formats across consoles.
ByteOrder converts between file markers and Python byte-order names. Compatibility checks do not parse file contents.
"""

import enum
from typing import Literal, Self


class ByteOrder(enum.Enum):
    BIG = ">"
    LITTLE = "<"

    @property
    def bom(self) -> bytes:
        return b"\xfe\xff" if self is ByteOrder.BIG else b"\xff\xfe"

    @property
    def int_order(self) -> Literal["big", "little"]:
        """Name accepted by int.from_bytes() and int.to_bytes()."""
        return "big" if self is ByteOrder.BIG else "little"

    @classmethod
    def from_bom(cls, raw: bytes) -> Self:
        if raw == b"\xfe\xff":
            return cls.BIG

        if raw == b"\xff\xfe":
            return cls.LITTLE

        raise ValueError(f"expected a byte order mark, got {raw!r}")


class Family(enum.Enum):
    NITRO = "S"
    NW4R = "R"
    CTR = "C"
    CAFE = "F"

    JAUDIO1 = "JAudio1"
    JAUDIO2 = "JAudio2"

    # Game sound configuration filenames use the name Alto.
    ALTO = "Alto"

    @property
    def letter(self) -> str | None:
        """Signature prefix used by NintendoWare formats. None for families without a shared prefix."""
        if self in (Family.JAUDIO1, Family.JAUDIO2, Family.ALTO):
            return None

        return str(self.value)

    @property
    def display_name(self) -> str:
        return self.name if self.letter is not None else str(self.value)

    @property
    def platforms(self) -> frozenset["Platform"]:
        return frozenset(platform for platform in Platform if self in platform.families)

    @property
    def extension_prefix(self) -> str:
        """Shared extension prefix without the leading dot. Raises ValueError for families without one."""
        letter = self.letter
        if letter is None:
            raise ValueError(f"family {self.value!r} has no shared extension prefix")

        return letter.lower() if self is Family.NITRO else "b" + letter.lower()

    @classmethod
    def from_letter(cls, letter: str) -> Self:
        for family in cls:
            if family.letter == letter:
                return family

        raise ValueError(f"no format family uses signature prefix {letter!r}")


class Platform(enum.Enum):
    DS = "DS"
    GAMECUBE = "GameCube"
    WII = "Wii"
    THREE_DS = "3DS"
    WII_U = "Wii U"
    SWITCH = "Switch"
    SWITCH_2 = "Switch 2"

    @property
    def sdk_family(self) -> Family | None:
        return _TRAITS[self][0]

    @property
    def families(self) -> tuple[Family, ...]:
        sdk_family, others, _ = _TRAITS[self]
        return others if sdk_family is None else (sdk_family, *others)

    @property
    def byte_order(self) -> ByteOrder:
        return _TRAITS[self][2]

    @classmethod
    def from_family(cls, family: Family, byte_order: ByteOrder) -> Self:
        """Infer hardware from a format family and byte order.

        Raises ValueError when the pair is ambiguous or unsupported.
        """
        if family is Family.CAFE:
            return cls.WII_U if byte_order is ByteOrder.BIG else cls.SWITCH

        platforms = {Family.NITRO: cls.DS, Family.NW4R: cls.WII, Family.CTR: cls.THREE_DS}
        platform = platforms.get(family)
        if platform is None:
            raise ValueError(f"cannot infer a platform from family {family.value!r}")

        if byte_order is not platform.byte_order:
            order = byte_order.name.lower()
            raise ValueError(f"platform {platform.value!r} does not use {order}-endian files")

        return platform


_TRAITS: dict[Platform, tuple[Family | None, tuple[Family, ...], ByteOrder]] = {
    Platform.DS: (Family.NITRO, (), ByteOrder.LITTLE),
    Platform.GAMECUBE: (None, (Family.JAUDIO1, Family.JAUDIO2), ByteOrder.BIG),
    Platform.WII: (Family.NW4R, (Family.JAUDIO2,), ByteOrder.BIG),
    Platform.THREE_DS: (Family.CTR, (), ByteOrder.LITTLE),
    Platform.WII_U: (Family.CAFE, (), ByteOrder.BIG),
    Platform.SWITCH: (Family.CAFE, (Family.ALTO,), ByteOrder.LITTLE),
    Platform.SWITCH_2: (None, (Family.ALTO,), ByteOrder.LITTLE),
}


def is_file_compatible(
    file_family: Family, file_platform: Platform, *, target_family: Family, target_platform: Platform
) -> bool:
    """Check whether the target can use the same family's files without conversion."""
    if file_family is not target_family:
        return False

    if file_platform is target_platform:
        return True

    return file_family.letter is None and target_platform in file_family.platforms


def is_stream_compatible(
    file_family: Family, file_platform: Platform, *, target_family: Family, target_platform: Platform
) -> bool:
    """Include shared stream encodings that cross JAudio generations."""
    if is_file_compatible(file_family, file_platform, target_family=target_family, target_platform=target_platform):
        return True

    jaudio_families = (Family.JAUDIO1, Family.JAUDIO2)
    if file_family not in jaudio_families or target_family not in jaudio_families:
        return False

    return target_platform in file_family.platforms
