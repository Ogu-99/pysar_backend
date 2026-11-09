"""Native BS.1770 block energies.

codec.loudness resamples, gates and converts to LUFS around this call.
"""

from collections.abc import Sequence

from typing_extensions import Buffer

def block_energies(channels: Sequence[Buffer], coefficients: Sequence[float], block: int, hop: int, /) -> bytes:
    """Filter native-order PCM16 channels and return each block's summed mean square as native doubles.

    Blocks start every hop samples while they start inside the audio. Samples past the end count as silence.

    Raises:
        ValueError: If the channel lengths differ or block or hop isn't positive.
        MemoryError: If the energy buffers don't fit in memory.
    """
