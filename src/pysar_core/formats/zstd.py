"""Compress and decompress Zstandard-wrapped sound resources.

decompress() enforces the configured output limit before allocating decoded data. compress() writes a standard frame.
The zstandard package supplies the codec implementation.
"""

import zstandard

from pysar_core.binary import Buffer
from pysar_core.errors import FormatError, UnsupportedError, WriteError

MAGIC = b"\x28\xb5\x2f\xfd"
MAX_SIZE = 512 * 1024 * 1024


def is_zstd(data: Buffer) -> bool:
    return bytes(data[:4]) == MAGIC


def decompress(data: Buffer) -> bytes:
    if not is_zstd(data):
        raise FormatError("the data isn't compressed with Zstandard", code="bad-magic")

    view = memoryview(data)
    try:
        frame = zstandard.get_frame_parameters(view)
        if frame.dict_id:
            raise UnsupportedError(
                f"unsupported Zstandard dictionary ID {frame.dict_id}, expected a frame without a dictionary"
            )

        if frame.window_size > MAX_SIZE or (
            frame.content_size != zstandard.CONTENTSIZE_UNKNOWN and frame.content_size > MAX_SIZE
        ):
            raise UnsupportedError(f"zstandard resources larger than {MAX_SIZE:,} bytes are not supported")

        decoder = zstandard.ZstdDecompressor(max_window_size=MAX_SIZE // 1024)
        return decoder.decompress(view, max_output_size=MAX_SIZE, allow_extra_data=False)
    except zstandard.ZstdError as error:
        raise FormatError(f"cannot decompress Zstandard data of {len(data)} bytes") from error


def compress(data: Buffer) -> bytes:
    try:
        return zstandard.ZstdCompressor().compress(memoryview(data))
    except zstandard.ZstdError as error:
        raise WriteError(f"cannot compress {len(data)} bytes as Zstandard") from error
