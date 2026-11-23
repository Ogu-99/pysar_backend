"""Identify sound resources from their headers.

detect() returns file kind and format metadata without constructing editable models. Signed NintendoWare formats use
their header readers. JAudio formats also require format-specific recognition for unsigned files.
"""

import struct

from pysar_core.binary import Buffer
from pysar_core.errors import FormatError
from pysar_core.formats import bwav
from pysar_core.formats.jaudio import aaf, afc, baa, ibnk, ibnk0, strm, wsys
from pysar_core.formats.jaudio.common import VERSION as JAUDIO_VERSION
from pysar_core.formats.kinds import NITRO_STEMS, Detected, FileKind
from pysar_core.platform import ByteOrder, Family, Platform
from pysar_core.versions import Version

MIN_HEADER_SIZE = 0x14
_NITRO_KINDS = {stem: kind for kind, stem in NITRO_STEMS.items()}

_JAUDIO_SIGNATURES: dict[bytes, tuple[FileKind, int | None]] = {
    baa.MAGIC: (FileKind.SOUND_ARCHIVE, None),
    strm.MAGIC: (FileKind.STREAM, strm.HEADER_SIZE),
    ibnk.MAGIC: (FileKind.BANK, ibnk.SIZE_BIAS),
    wsys.MAGIC: (FileKind.WAVE_SYSTEM, 0),
}

_JAUDIO_SIZE_OFFSET = 4


def detect(data: Buffer, *, header_only: bool = False) -> Detected:
    """Identify a sound file.

    Args:
        header_only: Check a BWAV recording like bwav.checked_metadata() instead of reading it whole. Other files are
            only read up to their headers either way.
    """
    if len(data) < MIN_HEADER_SIZE:
        raise FormatError("the data is too short to be a sound file", code="truncated", where="the file header")

    if bytes(data[:4]) == b"BWAV":
        if header_only:
            bwav.checked_metadata(data)
            size = len(data)
        else:
            size = bwav.byte_size(data)
        return Detected("BWAV", FileKind.STREAM, Family.ALTO, Platform.SWITCH, Version(1, 0).of(Family.ALTO), size)

    jaudio = _jaudio_detected(data)
    if jaudio is not None:
        return jaudio

    magic = bytes(data[:4]).decode("ascii", "replace")
    try:
        family = Family.from_letter(magic[0])
        kind = _NITRO_KINDS[magic[1:]] if family is Family.NITRO else FileKind(magic[1:])
        byte_order = ByteOrder.from_bom(bytes(data[4:6]))
    except (KeyError, ValueError) as error:
        raise FormatError(
            f"not a sound file, it starts with {bytes(data[:6])!r}", offset=0, code="bad-magic", where="the file header"
        ) from error

    try:
        platform = Platform.from_family(family, byte_order)
    except ValueError as error:
        raise FormatError(
            f"cannot read byte order or version for {magic!r}", offset=4, code="bad-magic", where="the file header"
        ) from error

    if family in (Family.NITRO, Family.NW4R):
        raw_version, file_size = struct.unpack_from(byte_order.value + "HI", data, 6)
        version = Version.from_u16(raw_version)
    else:
        raw_version, file_size = struct.unpack_from(byte_order.value + "II", data, 8)
        version = Version.from_u32(raw_version, family)

    return Detected(magic, kind, family, platform, version, file_size)


def _jaudio_detected(data: Buffer) -> Detected | None:
    found = _JAUDIO_SIGNATURES.get(bytes(data[:4]))
    if found is None:
        return _unsigned_detected(data)

    if found[0] is FileKind.STREAM and not strm.is_strm(data):
        return None

    kind, size_bias = found
    family, platform = Family.JAUDIO2, Platform.WII
    if kind is FileKind.BANK and ibnk0.version_of(data) == ibnk0.VERSION:
        family, platform, size_bias = Family.JAUDIO1, Platform.GAMECUBE, 0

    file_size = len(data)
    if size_bias is not None:
        (stored,) = struct.unpack_from(">I", data, _JAUDIO_SIZE_OFFSET)
        file_size = stored + size_bias

    version = JAUDIO_VERSION.of(family)
    return Detected(kind.magic(family), kind, family, platform, version, file_size)


def _unsigned_detected(data: Buffer) -> Detected | None:
    if chr(data[0]).isalpha():
        return None

    if afc.is_afc(data):
        kind, file_size = FileKind.STREAM, afc.file_size(data)
    elif aaf.is_aaf(data):
        kind, file_size = FileKind.SOUND_ARCHIVE, len(data)
    else:
        return None

    family = Family.JAUDIO1
    version = JAUDIO_VERSION.of(family)
    magic = kind.magic(family)
    return Detected(magic, kind, family, Platform.GAMECUBE, version, file_size)
