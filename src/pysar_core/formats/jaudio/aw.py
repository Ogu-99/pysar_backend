"""Locate encoded wave data in JAudio AW companion files.

wave_data() resolves a WSYS wave range against AW bytes. layout() and pack() arrange encoded samples for writing.
AW files have no independent header or wave index.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from pysar_core.binary import Buffer, align_up
from pysar_core.errors import FormatError
from pysar_core.formats.jaudio.common import ALIGNMENT
from pysar_core.formats.jaudio.wsys import Wave, WaveGroup


@dataclass(slots=True)
class Aw:
    data: bytes | memoryview


def read(data: Buffer) -> Aw:
    return Aw(memoryview(data))


def write(aw: Aw) -> bytes:
    return bytes(aw.data)


def wave_data(aw: Buffer, wave: Wave) -> memoryview:
    end = wave.offset + wave.length
    if end > len(aw):
        raise FormatError(
            f"a wave goes from 0x{wave.offset:X} to 0x{end:X}, past the end of its .aw file (0x{len(aw):X})",
            code="truncated" if wave.offset < len(aw) else "bad-offset",
        )

    return memoryview(aw)[wave.offset : end]


def group_waves(aw: Buffer, group: WaveGroup) -> list[memoryview]:
    return [wave_data(aw, wave) for wave in group.waves]


def layout(sizes: Sequence[int]) -> tuple[list[int], int]:
    offsets = []
    position = 0
    for size in sizes:
        offsets.append(position)
        position = align_up(position + size, ALIGNMENT)

    return offsets, position


def pack(waves: Sequence[Buffer]) -> tuple[bytes, list[int]]:
    offsets, size = layout([len(wave) for wave in waves])
    data = bytearray(size)
    for offset, wave in zip(offsets, waves, strict=True):
        data[offset : offset + len(wave)] = wave

    return bytes(data), offsets
