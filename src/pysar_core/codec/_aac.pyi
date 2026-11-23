"""Native ADTS AAC decoding contract.

decode() returns interleaved signed 16-bit samples, the sample rate, the channel count and the number of frames it
decoded. max_frames 0 decodes all. The last item says why the next frame failed, or is None when every frame decoded.
"""

from typing_extensions import Buffer

def decode(data: Buffer, max_frames: int, /) -> tuple[bytes, int, int, int, str | None]: ...
