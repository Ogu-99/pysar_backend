"""Compress and decompress Nintendo LZ10 and LZ11 data.

decompress() wraps the native decoder with project exceptions. compress() writes LZ11 data.
is_lz() checks only the short header signature and cannot establish that a complete stream is valid.
"""

from pysar_core.binary import Buffer
from pysar_core.errors import FormatError, WriteError
from pysar_core.formats import _lz

LZ10 = 0x10
LZ11 = 0x11


def is_lz(data: Buffer) -> bool:
    return len(data) > 0 and data[0] in (LZ10, LZ11)


def decompress(data: Buffer) -> bytes:
    try:
        return _lz.decompress(data)
    except ValueError as error:
        raise FormatError(f"cannot decompress LZ data of {len(data)} bytes") from error


def compress(data: Buffer) -> bytes:
    try:
        return _lz.compress(data)
    except OverflowError as error:
        raise WriteError(f"cannot compress {len(data)} bytes as LZ11") from error
