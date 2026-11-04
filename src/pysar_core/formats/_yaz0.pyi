from typing_extensions import Buffer

def decompress(data: Buffer, /) -> bytes:
    """Return the data that Yaz0 compressed data holds.

    Raises ValueError for data that isn't Yaz0, or is broken.
    """

def compress(data: Buffer, level: int, /) -> bytes:
    """Return data compressed with Yaz0 at a level from 1 to 9.

    Raises ValueError for an invalid level and OverflowError if the
    uncompressed data is 4 GiB or larger.
    """
