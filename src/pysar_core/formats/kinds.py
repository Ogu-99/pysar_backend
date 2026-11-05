"""Describe detected sound-file kinds without importing parsers.

FileKind classifies the resource carried by a file. Detected records its format and optional header metadata.
Parser-backed recognition and format availability live in detection and support.
"""

import enum
from dataclasses import dataclass

from pysar_core.platform import ByteOrder, Family, Platform
from pysar_core.versions import Version


class FileKind(enum.Enum):
    SOUND_ARCHIVE = "SAR"
    STREAM = "STM"
    STREAM_PREFETCH = "STP"
    WAVE = "WAV"
    WAVE_ARCHIVE = "WAR"
    WAVE_SOUND = "WSD"
    BANK = "BNK"
    SEQUENCE = "SEQ"
    GROUP = "GRP"
    ANIM_SOUND = "ASD"
    SEQUENCE_ARCHIVE = "SSAR"
    WAVE_SYSTEM = "WSYS"
    SEQUENCE_COLLECTION = "BSC"

    def magic(self, family: Family) -> str:
        letter = family.letter
        if letter is None:
            return self._family_name(family)

        return letter + self._stem(family)

    def extension(self, family: Family) -> str:
        if family.letter is None:
            return "." + self._family_name(family).lower()

        return f".{family.extension_prefix}{self._stem(family).lower()}"

    def _family_name(self, family: Family) -> str:
        if family is Family.ALTO:
            names = {FileKind.STREAM: "BWAV", FileKind.SOUND_ARCHIVE: "BARS"}
        else:
            names = JAUDIO1_NAMES if family is Family.JAUDIO1 else JAUDIO_NAMES
        name = names.get(self)
        if name is None:
            raise ValueError(f"file kind {self.name.lower()!r} is unavailable for family {family.value!r}")

        return name

    def _stem(self, family: Family) -> str:
        if family is not Family.NITRO:
            return self.value

        stem = NITRO_STEMS.get(self)
        if stem is None:
            raise ValueError(f"the DS has no {self.name.lower()} files")

        return stem


NITRO_STEMS = {
    FileKind.SOUND_ARCHIVE: "DAT",
    FileKind.SEQUENCE: "SEQ",
    FileKind.SEQUENCE_ARCHIVE: "SAR",
    FileKind.BANK: "BNK",
    FileKind.WAVE_ARCHIVE: "WAR",
    FileKind.WAVE: "WAV",
    FileKind.STREAM: "TRM",
}

JAUDIO_NAMES = {
    FileKind.SOUND_ARCHIVE: "BAA",
    FileKind.STREAM: "AST",
    FileKind.BANK: "IBNK",
    FileKind.WAVE_SYSTEM: "WSYS",
    FileKind.WAVE_ARCHIVE: "AW",
    FileKind.SEQUENCE: "BMS",
    FileKind.SEQUENCE_COLLECTION: "BSC",
}

JAUDIO1_NAMES = {
    FileKind.SOUND_ARCHIVE: "AAF",
    FileKind.STREAM: "AFC",
    FileKind.BANK: "IBNK",
    FileKind.WAVE_SYSTEM: "WSYS",
    FileKind.WAVE_ARCHIVE: "AW",
    FileKind.SEQUENCE: "BMS",
}


@dataclass(frozen=True, slots=True)
class Detected:
    magic: str
    kind: FileKind
    family: Family
    platform: Platform
    version: Version
    file_size: int

    @property
    def byte_order(self) -> ByteOrder:
        return self.platform.byte_order
