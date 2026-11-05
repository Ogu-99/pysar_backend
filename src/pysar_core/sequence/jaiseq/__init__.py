"""Read and play JAudio sequence programs.

The public helpers decode JaiSeq command graphs and expose editable MML. JaiPlayer plays JAudio2 sequences.
The jaudio1 subpackage supplies JAudio1 dialects and playback. Both generations share the command representation.
"""

from pysar_core.sequence.jaiseq.bytecode import (
    Sequence,
    command_offsets,
    decode,
    encode,
    encode_command,
    ends_flow,
    references_of,
)
from pysar_core.sequence.jaiseq.commands import (
    Condition,
    Extended,
    ExtendedOpcode,
    Instruction,
    Item,
    JumpTable,
    Note,
    NoteOff,
    Opcode,
    Operand,
    Printf,
    Register,
    Wait,
)
from pysar_core.sequence.jaiseq.dialect import JAUDIO2, CommandInfo, Flow, JaiDialect, OperandType, Points
from pysar_core.sequence.jaiseq.listing import Listing, label_names, listing, reached, reached_listing
from pysar_core.sequence.jaiseq.player import DSP_VOICES, Bytecode, JaiPlayer
from pysar_core.sequence.jaiseq.registers import JaiRandom
from pysar_core.sequence.jaiseq.rhythm import CHORD_TRACK, looks_rhythmic
from pysar_core.sequence.jaiseq.tracks import JaiTrack, track_number

__all__ = [
    "CHORD_TRACK",
    "DSP_VOICES",
    "JAUDIO2",
    "Bytecode",
    "CommandInfo",
    "Condition",
    "Extended",
    "ExtendedOpcode",
    "Flow",
    "Instruction",
    "Item",
    "JaiDialect",
    "JaiPlayer",
    "JaiRandom",
    "JaiTrack",
    "JumpTable",
    "Listing",
    "Note",
    "NoteOff",
    "Opcode",
    "Operand",
    "OperandType",
    "Points",
    "Printf",
    "Register",
    "Sequence",
    "Wait",
    "command_offsets",
    "decode",
    "encode",
    "encode_command",
    "ends_flow",
    "label_names",
    "listing",
    "looks_rhythmic",
    "reached",
    "reached_listing",
    "references_of",
    "track_number",
]
