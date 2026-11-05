"""Type the native Nintendo LZ compression entry points.

The Python lz module adds format detection and project exceptions around these buffer-based calls.
"""

from typing_extensions import Buffer

def decompress(data: Buffer, /) -> bytes:
    """Decode an LZ10 or LZ11 stream.

    Raises:
        ValueError: If the compressed stream is malformed.
    """

def compress(data: Buffer, /) -> bytes:
    """Encode bytes as an LZ11 stream.

    Raises:
        OverflowError: If the input is at least 4 GiB.
    """
