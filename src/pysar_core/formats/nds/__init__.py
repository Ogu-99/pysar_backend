"""Expose Nintendo DS ROM reading and writing.

read() loads the filesystem and executable sections. write() serializes a Rom model.
The rom module defines stored records and the writing module plans their placement.
"""

from pysar_core.formats.nds.rom import (
    DIRECTORY_FLAG,
    DIRECTORY_IDS,
    DSI_FLAGS_OFFSET,
    DSI_UNIT_FLAG,
    END_OF_SUB_TABLE,
    HEADER_CHECKSUM_FIELD,
    HEADER_RSA_FLAG,
    LOGO_CHECKSUM,
    SEPARATOR,
    SOUND_ARCHIVE_SIGNATURE,
    FileEntry,
    Rom,
    RomHeader,
    crc16,
    is_nds,
    read,
)
from pysar_core.formats.nds.writing import (
    CAPACITY_UNIT,
    DOWNLOAD_PLAY_MAGIC,
    DOWNLOAD_PLAY_SIGNATURE_SIZE,
    FILE_ALIGNMENT,
    MAX_DEVICE_CAPACITY,
    PADDING,
    replace,
    write,
    write_parts,
)

__all__ = [
    "CAPACITY_UNIT",
    "DIRECTORY_FLAG",
    "DIRECTORY_IDS",
    "DOWNLOAD_PLAY_MAGIC",
    "DOWNLOAD_PLAY_SIGNATURE_SIZE",
    "DSI_FLAGS_OFFSET",
    "DSI_UNIT_FLAG",
    "END_OF_SUB_TABLE",
    "FILE_ALIGNMENT",
    "HEADER_CHECKSUM_FIELD",
    "HEADER_RSA_FLAG",
    "LOGO_CHECKSUM",
    "MAX_DEVICE_CAPACITY",
    "PADDING",
    "SEPARATOR",
    "SOUND_ARCHIVE_SIGNATURE",
    "FileEntry",
    "Rom",
    "RomHeader",
    "crc16",
    "is_nds",
    "read",
    "replace",
    "write",
    "write_parts",
]
