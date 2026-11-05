"""Native AFC sample conversion contracts.

The afc wrapper accepts sample arrays and adds JAudio container metadata.
"""

from typing_extensions import Buffer

def decode(
    data: Buffer, sample_count: int, bits: int = 4, start_sample: int = 0, hist1: int = 0, hist2: int = 0
) -> tuple[bytes, int, int]: ...
def encode(
    pcm: Buffer, bits: int = 4, hist1: int = 0, hist2: int = 0, closely: bool = False, plain_frame: int = -1
) -> tuple[bytes, int, int]: ...
