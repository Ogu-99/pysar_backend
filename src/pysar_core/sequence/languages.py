"""Select a sequence language from an archive family or command graph.

language_of() returns the adapter registered for a family. language_for() inspects a decoded sequence instead.
Adapters share bytecode and MML operations while retaining each sequence's dialect for playback.
"""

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
    name: str

    def takes(self, sequence: object) -> bool: ...

    def decode(self, data: Buffer, labels: Mapping[str, int]) -> SequenceT:
        """Decode entry points whose label values are byte offsets."""
        ...

    def encode(self, sequence: SequenceT) -> tuple[bytes, dict[str, int]]:
        """Return encoded bytes and the byte offset of each stored label."""
        ...

    def command_offsets(self, sequence: SequenceT) -> list[int]:
        """Return one byte offset for each item in sequence order."""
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
    ) -> SequencePlayer: ...

    def to_mml(self, sequence: SequenceT) -> str: ...

    def listing(self, sequence: SequenceT) -> Listing:
        """Return MML text with an item-to-line mapping."""
        ...

    def from_mml(self, text: str) -> SequenceT:
        """Parse MML and raise MmlError with all collected line diagnostics."""
        ...

    def read_listing(self, text: str) -> ReadText[SequenceT]:
        """Parse MML and retain the source line of every item."""
        ...

    def vocabulary(self) -> Vocabulary:
        """Describe supported MML words and argument shapes for editors."""
        ...

    def flow_of(
        self, sequence: SequenceT, start: str | Command, positions: Mapping[Any, int] | None = None
    ) -> SequenceFlow:
        """Describe reachable command positions and track branches."""
        ...

    def game_interface(
        self, sequence: SequenceT, start: str | Command, positions: Mapping[Any, int] | None = None
    ) -> GameInterface:
        """Describe game-controlled variables or ports used by a sequence."""
        ...


class SeqLanguage:
    """Adapt one SDK sequence dialect to the common language interface.

    Decoding and MML parsing use this adapter's dialect. Operations on an existing Sequence use its own dialect.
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
        return Player(sequence, start, voices=voices, voice_limit=voice_limit, ends_reported=ends_reported, **settings)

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
        self, sequence: Sequence, start: str | Command, positions: Mapping[Command | Data, int] | None = None
    ) -> SequenceFlow:
        return flow_of(sequence, start, positions)

    def game_interface(
        self, sequence: Sequence, start: str | Command, positions: Mapping[Command | Data, int] | None = None
    ) -> GameInterface:
        return interface_of(sequence, start, positions)


# Share one adapter because 3DS and Wii U SEQ commands use the same dialect.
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
        raise UnsupportedError(f"sequence playback and editing are unsupported for {family.display_name!r}")

    return language


def seq_language(family: Family) -> SeqLanguage:
    language = language_of(family)
    if not isinstance(language, SeqLanguage):
        raise UnsupportedError(f"family {family.display_name!r} uses {language.name!r} instead of SEQ")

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

    raise UnsupportedError(f"unsupported sequence type {type(sequence).__name__!r}")


_DIALECT_LANGUAGES: dict[str, JaiSeqLanguage] = {}


def language_for_dialect(dialect: JaiDialect) -> JaiSeqLanguage:
    for language in LANGUAGES.values():
        if isinstance(language, JaiSeqLanguage) and language.dialect is dialect:
            return language

    found = _DIALECT_LANGUAGES.get(dialect.name)
    if found is None or found.dialect is not dialect:
        found = _DIALECT_LANGUAGES[dialect.name] = JaiSeqLanguage(dialect)

    return found
