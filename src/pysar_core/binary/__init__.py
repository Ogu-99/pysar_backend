"""Read and assemble binary data.

BinaryReader checks byte ranges and BinaryWriter supports deferred fields and borrowed buffers.
The structs module builds declarative file records on these primitives. Alignment functions use byte offsets.
"""

from pysar_core.binary.reader import BinaryReader, Buffer, compile_struct
from pysar_core.binary.writer import BinaryWriter, Parts, Slot, view_of


def align_up(value: int, alignment: int) -> int:
    """Round a byte offset up to a multiple of alignment."""
    return (value + alignment - 1) // alignment * alignment


def largest_alignment(position: int, limit: int | None = None) -> int:
    """Find the largest power of two dividing position without exceeding limit.

    A zero position has alignment one unless an explicit limit permits more.
    """
    if limit is None:
        limit = max(position, 1)

    alignment = 1
    while alignment * 2 <= limit and position % (alignment * 2) == 0:
        alignment *= 2

    return alignment


__all__ = [
    "BinaryReader",
    "BinaryWriter",
    "Buffer",
    "Parts",
    "Slot",
    "align_up",
    "compile_struct",
    "largest_alignment",
    "view_of",
]
