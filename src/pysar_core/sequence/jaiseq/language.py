"""Adapt JaiSeq operations to the common sequence language interface.

JaiSeqLanguage binds bytecode and MML conversion to one dialect. Its player() method selects the matching JAudio
generation and rejects settings that the engine does not support.
"""

from collections.abc import Mapping
from typing import Any

from pysar_core.binary import Buffer
from pysar_core.errors import UnsupportedError
from pysar_core.sequence.commands import Command
from pysar_core.sequence.flow import SequenceFlow
from pysar_core.sequence.game_interface import GameInterface
from pysar_core.sequence.jaiseq import flow, game_interface, mml
from pysar_core.sequence.jaiseq.bytecode import Sequence, command_offsets, decode, encode
from pysar_core.sequence.jaiseq.dialect import JAUDIO2, JaiDialect
from pysar_core.sequence.jaiseq.jaudio1.player import Jai1Player
from pysar_core.sequence.jaiseq.player import DSP_VOICES, Bytecode, JaiPlayer
from pysar_core.sequence.mml import Listing, Vocabulary
from pysar_core.sequence.tracks import DEFAULT_PRIORITY
from pysar_core.sequence.voices import VoiceModel

_SEQ_SETTINGS = {
    "tracks": None,
    "variables": None,
    "choices": None,
    "channel_priority": DEFAULT_PRIORITY,
    "release_priority_fix": False,
    "record_draws": False,
}


class JaiSeqLanguage:
    name = "JaiSeq"

    def __init__(self, dialect: JaiDialect = JAUDIO2) -> None:
        self.dialect = dialect

    def takes(self, sequence: object) -> bool:
        if isinstance(sequence, Bytecode):
            sequence = sequence.sequence

        return isinstance(sequence, Sequence) and sequence.dialect is self.dialect

    def decode(self, data: Buffer, labels: Mapping[str, int]) -> Sequence:
        return decode(data, labels, self.dialect)

    def encode(self, sequence: Sequence) -> tuple[bytes, dict[str, int]]:
        return encode(sequence)

    def command_offsets(self, sequence: Sequence) -> list[int]:
        return command_offsets(sequence)

    def player(
        self,
        sequence: Sequence | Bytecode,
        start: str | Command,
        *,
        voices: VoiceModel | None = None,
        voice_limit: int = DSP_VOICES,
        ends_reported: bool = False,
        **settings: Any,
    ) -> JaiPlayer:
        own = {}
        names = ["muted", "ports", "random"]
        if self.dialect.generation == 1:
            names.append("request")
        else:
            names.append("sync_answers")

        for name, value in settings.items():
            if name in names:
                own[name] = value
            elif name not in _SEQ_SETTINGS:
                raise TypeError(f"unknown JaiSeq player setting {name!r}")
            elif not _is_default(value, _SEQ_SETTINGS[name]):
                raise UnsupportedError(f"setting {name!r} is unsupported for JaiSeq playback")

        player = Jai1Player if self.dialect.generation == 1 else JaiPlayer
        return player(sequence, start, voices=voices, voice_limit=voice_limit, ends_reported=ends_reported, **own)

    def to_mml(self, sequence: Sequence) -> str:
        return mml.to_mml(sequence)

    def listing(self, sequence: Sequence) -> Listing:
        return mml.listing(sequence)

    def from_mml(self, text: str) -> Sequence:
        return mml.from_mml(text, self.dialect)

    def read_listing(self, text: str) -> mml.ReadListing:
        return mml.read_listing(text, self.dialect)

    def vocabulary(self) -> Vocabulary:
        return mml.vocabulary(self.dialect)

    def flow_of(
        self, sequence: Sequence, start: str | Command, positions: Mapping[Any, int] | None = None
    ) -> SequenceFlow:
        return flow.flow_of(sequence, start, positions)

    def game_interface(
        self, sequence: Sequence, start: str | Command, positions: Mapping[Any, int] | None = None
    ) -> GameInterface:
        return game_interface.game_interface(sequence, start, positions)


def _is_default(value: object, default: object) -> bool:
    if value is None or value == default:
        return True

    return isinstance(value, Mapping | list | tuple | set) and not value
