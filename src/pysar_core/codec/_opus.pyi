"""Native Opus packet conversion contracts.

Encoder and decoder capsules retain state between packets. The opus wrapper provides planar Audio conversion.
"""

from typing import NewType

from typing_extensions import Buffer

Encoder = NewType("Encoder", object)
Decoder = NewType("Decoder", object)

def encoder(sample_rate: int, channels: int, bitrate: int, /) -> tuple[Encoder, int]: ...
def decoder(sample_rate: int, channels: int, /) -> Decoder: ...
def encode(encoder: Encoder, pcm: Buffer, /) -> tuple[bytes, int]: ...
def decode(decoder: Decoder, packet: Buffer, /) -> bytes: ...
def packet_samples(packet: Buffer, sample_rate: int, /) -> int: ...
