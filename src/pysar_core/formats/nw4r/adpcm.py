"""Define DSP-ADPCM state records for Wii sound files.

Wave and stream headers embed these coefficient and history records. Codec implementations consume the same values
when decoding samples or resuming playback at a loop.
"""

from dataclasses import field
from typing import Annotated

from pysar_core.binary.structs import Struct, s16, u16


class AdpcmParam(Struct):
    coef: Annotated[tuple[s16, ...], 16] = (0,) * 16
    gain: u16 = 0
    pred_scale: u16 = 0
    yn1: s16 = 0
    yn2: s16 = 0


class AdpcmLoopParam(Struct):
    loop_pred_scale: u16 = 0
    loop_yn1: s16 = 0
    loop_yn2: s16 = 0


class AdpcmParamSet(Struct, size=0x2E):
    adpcm_param: AdpcmParam = field(default_factory=AdpcmParam)
    adpcm_loop_param: AdpcmLoopParam = field(default_factory=AdpcmLoopParam)
