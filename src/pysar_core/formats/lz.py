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
        raise FormatError(str(error)) from None


def compress(data: Buffer) -> bytes:
    try:
        return _lz.compress(data)
    except OverflowError as error:
        raise WriteError(str(error)) from None
