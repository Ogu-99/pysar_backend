"""Retain standalone JaiSeq bytecode files.

read() and write() preserve raw BMS bytes. Instruction decoding belongs to sequence.jaiseq.
"""

from dataclasses import dataclass

from pysar_core.binary import Buffer


@dataclass(slots=True)
class Bms:
    data: bytes | memoryview


def read(data: Buffer) -> Bms:
    return Bms(memoryview(data))


def write(bms: Bms) -> bytes:
    return bytes(bms.data)
