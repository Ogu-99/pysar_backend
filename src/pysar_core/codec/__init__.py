"""Encode and decode sampled audio.

The public helpers expose DSP-ADPCM conversion and resampling. Platform submodules connect these codecs to Nintendo
audio containers.
"""

from pysar_core.codec.dsp_adpcm import (
    DecoderState,
    Encoded,
    calculate_coefficients,
    decode,
    encode,
    encode_channels,
    state_at,
)
from pysar_core.codec.resampling import StreamResampler, resampled

__all__ = [
    "DecoderState",
    "Encoded",
    "StreamResampler",
    "calculate_coefficients",
    "decode",
    "encode",
    "encode_channels",
    "resampled",
    "state_at",
]
