from typing_extensions import Buffer

def decompress(data: Buffer, /) -> bytes:
    """Decompress LZ10 or LZ11 compressed data.
    Raises ValueError for invalid data.
    """

def compress(data: Buffer, /) -> bytes:
    """Compress data with LZ11.
    Raises OverflowError if the uncompressed data is 4 GiB or larger.
    """
