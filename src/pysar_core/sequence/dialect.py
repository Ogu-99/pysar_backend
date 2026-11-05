"""Describe SEQ encodings and playback differences between platforms.

DIALECTS maps archive families to their sequence dialect. A Dialect records opcode availability and interpreter limits.
The Wii U uses the same SEQ dialect as the 3DS despite differences in its surrounding file formats.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Self

from pysar_core.platform import ByteOrder, Family
from pysar_core.sequence.commands import NEWER_EX_OPCODES, NEWER_OPCODES, ExOpcode, Opcode

NITRO_FRAME_SECONDS = 64 * 2728 / 33_513_982


@dataclass(frozen=True, slots=True)
class Opcodes:
    by_byte: Mapping[int, int]
    ex_by_byte: Mapping[int, int]
    bytes: Mapping[int, int]
    ex_bytes: Mapping[int, int]

    @classmethod
    def of(cls, by_byte: Mapping[int, int], ex_by_byte: Mapping[int, int]) -> Self:
        return cls(
            by_byte,
            ex_by_byte,
            {opcode: byte for byte, opcode in by_byte.items()},
            {opcode: byte for byte, opcode in ex_by_byte.items()},
        )


@dataclass(frozen=True, slots=True)
class Dialect:
    name: str
    byte_order: ByteOrder
    opcodes: Opcodes | None
    byte_ex_opcodes: range
    call_stack_depth: int
    marks_loops: bool
    commands_per_tick: int | None
    frame_seconds: float | None
    tempo_wraps: bool
    track_variables: bool
    lfos: int
    banks: int
    timed_volumes: bool
    key_group_release: int | None
    newer_commands: bool

    @property
    def picks_banks(self) -> bool:
        return self.banks > 1

    @property
    def has_extra_lfos(self) -> bool:
        return self.lfos > 1

    def has(self, opcode: int) -> bool:
        return self.opcodes is None or opcode in self.opcodes.bytes

    @property
    def has_times(self) -> bool:
        return self.stores(Opcode.TIME)

    def stores(self, opcode: int) -> bool:
        return self.opcodes is None or opcode in self.opcodes.bytes

    def stores_ex(self, opcode: int) -> bool:
        return self.opcodes is None or opcode in self.opcodes.ex_bytes

    def knows(self, opcode: int) -> bool:
        newer = opcode in NEWER_OPCODES and not self.newer_commands
        return self.stores(opcode) and not newer

    def knows_ex(self, opcode: int) -> bool:
        newer = opcode in NEWER_EX_OPCODES and not self.newer_commands
        return self.stores_ex(opcode) and not newer


_NITRO_COMMANDS = {
    0x80: Opcode.WAIT,
    0x81: Opcode.PRG,
    0x93: Opcode.OPEN_TRACK,
    0x94: Opcode.JUMP,
    0x95: Opcode.CALL,
    0xA0: Opcode.RANDOM,
    0xA1: Opcode.VARIABLE,
    0xA2: Opcode.IF,
    **{opcode: Opcode(opcode) for opcode in range(Opcode.PAN, Opcode.PRINTVAR + 1)},
    0xE0: Opcode.MOD_DELAY,
    0xE1: Opcode.TEMPO,
    0xE3: Opcode.SWEEP_PITCH,
    0xFC: Opcode.LOOP_END,
    0xFD: Opcode.RET,
    0xFE: Opcode.ALLOC_TRACK,
    0xFF: Opcode.FIN,
}
_NITRO_VARIABLE_COMMANDS = {
    0xB0: ExOpcode.SETVAR,
    0xB1: ExOpcode.ADDVAR,
    0xB2: ExOpcode.SUBVAR,
    0xB3: ExOpcode.MULVAR,
    0xB4: ExOpcode.DIVVAR,
    0xB5: ExOpcode.SHIFTVAR,
    0xB6: ExOpcode.RANDVAR,
    0xB8: ExOpcode.CMP_EQ,
    0xB9: ExOpcode.CMP_GE,
    0xBA: ExOpcode.CMP_GT,
    0xBB: ExOpcode.CMP_LE,
    0xBC: ExOpcode.CMP_LT,
    0xBD: ExOpcode.CMP_NE,
}

NITRO = Dialect(
    name="DS",
    byte_order=ByteOrder.LITTLE,
    opcodes=Opcodes.of(_NITRO_COMMANDS, _NITRO_VARIABLE_COMMANDS),
    byte_ex_opcodes=range(0),
    call_stack_depth=3,
    marks_loops=False,
    commands_per_tick=None,
    frame_seconds=NITRO_FRAME_SECONDS,
    tempo_wraps=True,
    track_variables=False,
    lfos=1,
    banks=1,
    timed_volumes=False,
    key_group_release=None,
    newer_commands=False,
)

WII = Dialect(
    name="Wii",
    byte_order=ByteOrder.BIG,
    opcodes=None,
    byte_ex_opcodes=range(0),
    call_stack_depth=3,
    marks_loops=True,
    commands_per_tick=None,
    frame_seconds=None,
    tempo_wraps=False,
    track_variables=True,
    lfos=1,
    banks=1,
    timed_volumes=False,
    key_group_release=None,
    newer_commands=False,
)

CTR = Dialect(
    name="3DS and Wii U",
    byte_order=ByteOrder.BIG,
    opcodes=None,
    byte_ex_opcodes=range(0xA0, 0xC0),
    call_stack_depth=10,
    marks_loops=True,
    commands_per_tick=10000,
    frame_seconds=None,
    tempo_wraps=False,
    track_variables=True,
    lfos=4,
    banks=4,
    timed_volumes=True,
    key_group_release=126,
    newer_commands=True,
)

DIALECTS: Mapping[Family, Dialect] = {Family.NITRO: NITRO, Family.NW4R: WII, Family.CTR: CTR, Family.CAFE: CTR}
