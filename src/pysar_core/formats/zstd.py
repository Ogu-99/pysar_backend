import zstandard

from pysar_core.binary import Buffer
from pysar_core.errors import FormatError, UnsupportedError, WriteError

MAGIC = b"\x28\xb5\x2f\xfd"
MAX_SIZE = 512 * 1024 * 1024


def is_zstd(data: Buffer) -> bool:
    return bytes(data[:4]) == MAGIC


def decompress(data: Buffer) -> bytes:
    if not is_zstd(data):
        raise FormatError("The data isn't compressed with Zstandard")

    view = memoryview(data)
    try:
        frame = zstandard.get_frame_parameters(view)
        if frame.dict_id:
            raise UnsupportedError(
                f"This Zstandard frame requires dictionary {frame.dict_id}. "
                f"Dictionary-compressed resources are not supported.")

        if frame.window_size > MAX_SIZE or (
            frame.content_size != zstandard.CONTENTSIZE_UNKNOWN
            and frame.content_size > MAX_SIZE
        ):
            raise UnsupportedError(f"Zstandard resources larger than {MAX_SIZE:,} bytes are not supported.")

        decoder = zstandard.ZstdDecompressor(max_window_size=MAX_SIZE // 1024)
        return decoder.decompress(view, max_output_size=MAX_SIZE, allow_extra_data=False)
    except zstandard.ZstdError as error:
        raise FormatError(f"Cannot decompress this Zstandard resource: {error}") from error


def compress(data: Buffer) -> bytes:
    try:
        return zstandard.ZstdCompressor().compress(memoryview(data))
    except zstandard.ZstdError as error:
        raise WriteError(f"Cannot compress this Zstandard resource: {error}") from error
