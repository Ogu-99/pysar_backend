"""Select JAudio1 opcode tables for supported games.

JAUDIO1 is the common dialect. The game-specific variants account for commands whose stored operands differ.
All variants use the shared JaiDialect interface and JAudio1 playback generation.
"""

from dataclasses import replace

from pysar_core.sequence.jaiseq.dialect import CommandInfo, JaiDialect, OperandType
from pysar_core.sequence.jaiseq.jaudio1.opcodes import COMMANDS, CONDITION_MASK, NOTE_OFFS, NOTES, TABLE, Opcode1
from pysar_core.sequence.jaiseq.jaudio1.stored import CommandWriter1, read_command

PREFIXES = range(Opcode1.PREFIX, Opcode1.REGISTER_OPCODE)
STACK_DEPTH = 8
PRINTF_BUFFER = 0x80

JAUDIO1 = JaiDialect(
    name="JAudio1",
    notes=NOTES,
    note_offs=NOTE_OFFS,
    prefixes=PREFIXES,
    first_opcode=TABLE,
    commands=COMMANDS,
    extended={},
    extended_count=0,
    variable_length_bytes=0,
    call_stack_depth=STACK_DEPTH,
    printf_buffer=PRINTF_BUFFER,
    condition_mask=CONDITION_MASK,
    generation=1,
    reader=read_command,
    writer=CommandWriter1,
)

_U8 = OperandType.U8
_U16 = OperandType.U16
_JASYSTEM_CHANGES = {
    Opcode1.CONNECT_NAME: None,
    Opcode1.NOP_D3: None,
    Opcode1.CONNECT_OPEN: CommandInfo("vib_depth", (_U8,)),
    Opcode1.CONNECT_CLOSE: CommandInfo("vib_depth_midi", (_U16,)),
    0xF3: CommandInfo("volume_mode", (_U8,)),
    0xF4: CommandInfo("vib_pitch", (_U8,)),
    Opcode1.CHECK_WAVE: CommandInfo("check_wave", (_U16,)),
}
_JASYSTEM_COMMANDS = {
    **{opcode: info for opcode, info in COMMANDS.items() if opcode not in _JASYSTEM_CHANGES},
    **{opcode: info for opcode, info in _JASYSTEM_CHANGES.items() if info is not None},
}
JASYSTEM1 = replace(JAUDIO1, name="JASystem", commands=_JASYSTEM_COMMANDS)
DIALECTS_1 = {dialect.name: dialect for dialect in (JAUDIO1, JASYSTEM1)}
