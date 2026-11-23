"""Native FLAC, Ogg Vorbis and MP3 decoding contracts.

Each call decodes a whole file to interleaved signed 16-bit samples. The audio_files wrapper reads loops from the tags.
"""

from typing_extensions import Buffer

def decode_flac(data: Buffer, /) -> tuple[bytes, int, int, list[bytes], list[bytes]]: ...
def decode_vorbis(data: Buffer, /) -> tuple[bytes, int, int, list[bytes]]: ...
def decode_mp3(data: Buffer, /) -> tuple[bytes, int, int]: ...
