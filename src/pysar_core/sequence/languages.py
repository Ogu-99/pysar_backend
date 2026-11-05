from collections.abc import Mapping
from typing import Any, Protocol, TypeVar

from pysar_core.binary import Buffer
from pysar_core.errors import UnsupportedError
from pysar_core.platform import Family
from pysar_core.sequence import bytecode, mml
from pysar_core.sequence.bytecode import Sequence
from pysar_core.sequence.commands import Command, Data
from pysar_core.sequence.dialect import CTR, NITRO, WII, Dialect
from pysar_core.sequence.flow import SequenceFlow, flow_of
from pysar_core.sequence.game_interface import GameInterface
from pysar_core.sequence.game_interface import game_interface as interface_of
from pysar_core.sequence.jaiseq.bytecode import Sequence as JaiSequence
from pysar_core.sequence.jaiseq.dialect import JaiDialect
from pysar_core.sequence.jaiseq.jaudio1.dialect import JAUDIO1
from pysar_core.sequence.jaiseq.language import JaiSeqLanguage
from pysar_core.sequence.jaiseq.player import Bytecode
from pysar_core.sequence.mml import Listing, ReadListing, Vocabulary
from pysar_core.sequence.player import Player
from pysar_core.sequence.playing import SequencePlayer
from pysar_core.sequence.voices import MAX_VOICES, VoiceModel

SequenceT = TypeVar("SequenceT")
SequenceT_co = TypeVar("SequenceT_co", covariant=True)

AnySequence = Sequence | JaiSequence
PlayedCode = AnySequence | Bytecode


class ReadText(Protocol[SequenceT_co]):
    @property
    def sequence(self) -> SequenceT_co: ...

    @property
    def lines(self) -> list[int]: ...


class Language(Protocol[SequenceT]):
    # The name of the language, like "SEQ", for messages
    name: str

    def takes(self, sequence: object) -> bool:
        """Return whether a sequence is of the language and the family."""
        ...

    def decode(self, data: Buffer, labels: Mapping[str, int]) -> SequenceT:
        """Decode bytecode given the offsets of its labels by name."""
        ...

    def encode(self, sequence: SequenceT) -> tuple[bytes, dict[str, int]]:
        """Return the bytecode of a sequence and the offsets of its labels."""
        ...

    def command_offsets(self, sequence: SequenceT) -> list[int]:
        """Return where each item of a sequence starts in its bytecode."""
        ...

    def player(
        self,
        sequence: SequenceT,
        start: str | Command,
        *,
        voices: VoiceModel | None = None,
        voice_limit: int = MAX_VOICES,
        ends_reported: bool = False,
        **settings: Any,
    ) -> SequencePlayer:
        ...

    def to_mml(self, sequence: SequenceT) -> str:
        """Return the text of a sequence."""
        ...

    def listing(self, sequence: SequenceT) -> Listing:
        """Return the text of a sequence with the line of each item."""
        ...

    def from_mml(self, text: str) -> SequenceT:
        """Read a sequence from text raising MmlError with every mistake."""
        ...

    def read_listing(self, text: str) -> ReadText[SequenceT]:
        """Read a sequence from text, with the line of each of its items."""
        ...

    def vocabulary(self) -> Vocabulary:
        """Return the words of the text, for editors."""
        ...

    def flow_of(
        self,
        sequence: SequenceT,
        start: str | Command,
        positions: Mapping[Any, int] | None = None,
    ) -> SequenceFlow:
        """Return which commands run on which tracks and the edges."""
        ...

    def game_interface(
        self,
        sequence: SequenceT,
        start: str | Command,
        positions: Mapping[Any, int] | None = None,
    ) -> GameInterface:
        """Return what the game can use of a sequence."""
        ...


class SeqLanguage:
    """SEQ, the language of the sequences of Nintendo's SDKs, in a dialect.

    Decoding and reading text make sequences of the dialect. Everything
    else works on a sequence in its own dialect, which it knows.
    """

    name = "SEQ"

    def __init__(self, dialect: Dialect) -> None:
        self.dialect = dialect

    def takes(self, sequence: object) -> bool:
        return isinstance(sequence, Sequence) and sequence.dialect is self.dialect

    def decode(self, data: Buffer, labels: Mapping[str, int]) -> Sequence:
        return bytecode.decode(data, labels, self.dialect)

    def encode(self, sequence: Sequence) -> tuple[bytes, dict[str, int]]:
        return bytecode.encode(sequence)

    def command_offsets(self, sequence: Sequence) -> list[int]:
        return bytecode.command_offsets(sequence)

    def player(
        self,
        sequence: Sequence,
        start: str | Command,
        *,
        voices: VoiceModel | None = None,
        voice_limit: int = MAX_VOICES,
        ends_reported: bool = False,
        **settings: Any,
    ) -> Player:
        """Return a Player of a sequence, with the settings of Player."""
        return Player(
            sequence,
            start,
            voices=voices,
            voice_limit=voice_limit,
            ends_reported=ends_reported,
            **settings,
        )

    def to_mml(self, sequence: Sequence) -> str:
        return mml.to_mml(sequence)

    def listing(self, sequence: Sequence) -> Listing:
        return mml.listing(sequence)

    def from_mml(self, text: str) -> Sequence:
        return mml.from_mml(text, self.dialect)

    def read_listing(self, text: str) -> ReadListing:
        return mml.read_listing(text, self.dialect)

    def vocabulary(self) -> Vocabulary:
        return mml.vocabulary(self.dialect)

    def flow_of(
        self,
        sequence: Sequence,
        start: str | Command,
        positions: Mapping[Command | Data, int] | None = None,
    ) -> SequenceFlow:
        return flow_of(sequence, start, positions)

    def game_interface(
        self,
        sequence: Sequence,
        start: str | Command,
        positions: Mapping[Command | Data, int] | None = None,
    ) -> GameInterface:
        return interface_of(sequence, start, positions)


# The 3DS and the Wii U share a dialect
_CTR_SEQ = SeqLanguage(CTR)

LANGUAGES: Mapping[Family, Language[Any]] = {
    Family.NITRO: SeqLanguage(NITRO),
    Family.NW4R: SeqLanguage(WII),
    Family.CTR: _CTR_SEQ,
    Family.CAFE: _CTR_SEQ,
    Family.JAUDIO1: JaiSeqLanguage(JAUDIO1),
    Family.JAUDIO2: JaiSeqLanguage(),
}


def language_of(family: Family) -> Language[Any]:
    language = LANGUAGES.get(family)
    if language is None:
        raise UnsupportedError(f"pysar_core can't play or edit {family.display_name} sequences yet")

    return language


def seq_language(family: Family) -> SeqLanguage:
    language = language_of(family)
    if not isinstance(language, SeqLanguage):
        raise UnsupportedError(f"{family.display_name} sequences use {language.name}, not SEQ.")

    return language


def language_for(sequence: object) -> Language[Any]:
    for language in LANGUAGES.values():
        if language.takes(sequence):
            return language

    if isinstance(sequence, Sequence):
        return SeqLanguage(sequence.dialect)

    if isinstance(sequence, Bytecode):
        sequence = sequence.sequence

    if isinstance(sequence, JaiSequence):
        return language_for_dialect(sequence.dialect)

    raise UnsupportedError(f"No sequence language supports {type(sequence).__name__}.")


_DIALECT_LANGUAGES: dict[str, JaiSeqLanguage] = {}


def language_for_dialect(dialect: JaiDialect) -> JaiSeqLanguage:
    for language in LANGUAGES.values():
        if isinstance(language, JaiSeqLanguage) and language.dialect is dialect:
            return language

    found = _DIALECT_LANGUAGES.get(dialect.name)
    if found is None or found.dialect is not dialect:
        found = _DIALECT_LANGUAGES[dialect.name] = JaiSeqLanguage(dialect)

    return found
