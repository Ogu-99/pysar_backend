"""Expose JAudio1 dialects and sound-effect playback.

Jai1Player runs JAudio1 sequences through the shared JaiSeq interface. read_se_engine() discovers the port requests
needed to play sound effects from an archive's sequence engine.
"""

from pysar_core.sequence.jaiseq.jaudio1.clock import Jai1Clock
from pysar_core.sequence.jaiseq.jaudio1.dialect import JAUDIO1
from pysar_core.sequence.jaiseq.jaudio1.opcodes import COMMANDS, Opcode1
from pysar_core.sequence.jaiseq.jaudio1.player import Jai1Player, PortRequest
from pysar_core.sequence.jaiseq.jaudio1.registers import Jai1Random
from pysar_core.sequence.jaiseq.jaudio1.se import SeEngine, read_se_engine
from pysar_core.sequence.jaiseq.jaudio1.tracks import Jai1Track

__all__ = [
    "COMMANDS",
    "JAUDIO1",
    "Jai1Clock",
    "Jai1Player",
    "Jai1Random",
    "Jai1Track",
    "Opcode1",
    "PortRequest",
    "SeEngine",
    "read_se_engine",
]
