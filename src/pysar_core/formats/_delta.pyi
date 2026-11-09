"""Type the native delta encoder.

The Python deltas module adds the header, compression and decoding around this buffer-based call.
"""

from typing_extensions import Buffer

def encode(base: Buffer, data: Buffer, /) -> bytes:
    """Write the instructions that rebuild data from base, without header or compression.

    Raises:
        MemoryError: If the base index or the instructions don't fit in memory.
    """
