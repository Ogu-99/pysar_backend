"""Type the native Yaz0 compression entry points.

The Python yaz0 module adds header checks and project exceptions around these buffer-based calls.
"""

from typing_extensions import Buffer

def decompress(data: Buffer, /) -> bytes:
    """Decode a complete Yaz0 stream.

    Raises:
        ValueError: If the header or compressed data is malformed.
    """

def compress(data: Buffer, level: int, /) -> bytes:
    """Encode a Yaz0 stream at the requested compression level.

    Args:
        level: Compression level from 1 through 9.

    Raises:
        ValueError: If the level is outside that range.
        OverflowError: If the input is at least 4 GiB.
    """
