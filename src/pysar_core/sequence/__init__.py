"""Read and play Nintendo sequence programs.

This package exposes SEQ bytecode and MML editing alongside event playback. language_of() selects the SEQ or JaiSeq
adapter for an archive family. Rendering audio and resolving archive resources belong to other packages.
"""

from pysar_core.sequence.bytecode import Sequence, alloctrack_at, decode, decode_command, encode
from pysar_core.sequence.commands import (
    AllocTrack,
    Argument,
    Command,
    Data,
    ExCommand,
    ExOpcode,
    Jump,
    Note,
    Opcode,
    OpenTrack,
    Random,
    Simple,
    Variable,
)
from pysar_core.sequence.dialect import CTR, DIALECTS, NITRO, WII, Dialect
from pysar_core.sequence.flow import Branch, Edge, SequenceFlow, flow_of
from pysar_core.sequence.game_interface import GameInterface, game_interface
from pysar_core.sequence.languages import LANGUAGES, Language, language_for, language_of, seq_language
from pysar_core.sequence.loops import Loop
from pysar_core.sequence.mml import Listing, from_mml, listing, to_mml
from pysar_core.sequence.player import Player
from pysar_core.sequence.playing import Performance, PlayerWarning, SequencePlayer, perform
from pysar_core.sequence.randomness import Draw, GameRandom
from pysar_core.sequence.voices import VoiceInfo, VoiceModel

__all__ = [
    "CTR",
    "DIALECTS",
    "LANGUAGES",
    "NITRO",
    "WII",
    "AllocTrack",
    "Argument",
    "Branch",
    "Command",
    "Data",
    "Dialect",
    "Draw",
    "Edge",
    "ExCommand",
    "ExOpcode",
    "GameInterface",
    "GameRandom",
    "Jump",
    "Language",
    "Listing",
    "Loop",
    "Note",
    "Opcode",
    "OpenTrack",
    "Performance",
    "Player",
    "PlayerWarning",
    "Random",
    "Sequence",
    "SequenceFlow",
    "SequencePlayer",
    "Simple",
    "Variable",
    "VoiceInfo",
    "VoiceModel",
    "alloctrack_at",
    "decode",
    "decode_command",
    "encode",
    "flow_of",
    "from_mml",
    "game_interface",
    "language_for",
    "language_of",
    "listing",
    "perform",
    "seq_language",
    "to_mml",
]
