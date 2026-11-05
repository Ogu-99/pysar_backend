"""Convert sequence sounds between SEQ and the two JaiSeq dialects.

transcribed() records a source performance. The ported_to_* functions generate destination code and merge its banks.
They replay the result to check it against the source score. None means callers should render the sound to audio.

Conversion preserves observed random choices and game inputs. It does not recreate the source's interactive behavior.
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import Any

from pysar_core.errors import PysarCoreError, UnsupportedError, WriteError
from pysar_core.model import SoundArchive
from pysar_core.model.families import is_se_engine
from pysar_core.model.items import SequenceSound
from pysar_core.pasting import jaudio_banks
from pysar_core.pasting.envelopes import NoteEnvelope
from pysar_core.pasting.jaiseq_writing import EffectEntry, jaiseq_code
from pysar_core.pasting.jaudio_banks import JaudioBank
from pysar_core.pasting.merged_banks import for_sdk, merged_bank
from pysar_core.pasting.score_comparing import differences
from pysar_core.pasting.scores import InstrumentKey, Language, Score, Setting, score_of
from pysar_core.pasting.seq_writing import seq_code
from pysar_core.platform import Family
from pysar_core.playback.sequences import banks_of, sequence_player
from pysar_core.rendering.engine import file_values
from pysar_core.rendering.instruments import Banks, Instruments, NumberedBanks
from pysar_core.sequence.commands import Opcode
from pysar_core.sequence.dialect import DIALECTS, Dialect
from pysar_core.sequence.jaiseq import JAUDIO2
from pysar_core.sequence.jaiseq import Sequence as JaiSequence
from pysar_core.sequence.jaiseq.jaudio1 import JAUDIO1
from pysar_core.sequence.jaiseq.tracks import track_number
from pysar_core.sequence.languages import AnySequence, language_for
from pysar_core.sequence.playing import DEFAULT_MAX_TICKS, Performance, SequencePlayer, perform
from pysar_core.sounds.banks import Bank

TRANSCRIBED_LOOPS = 1
LANGUAGES = {Family.JAUDIO2: Language.JAUDIO2, Family.JAUDIO1: Language.JAUDIO1}


@dataclass(slots=True)
class Port:
    """Hold converted sequence code and the merged bank it plays."""

    sequence: AnySequence
    label: str
    bank: Bank
    notes: list[str] = field(default_factory=list)


def language_of(family: Family) -> Language:
    """Identify the sequence language used by an archive family."""
    return LANGUAGES.get(family, Language.SEQ)


def ports(source: SoundArchive, target: SoundArchive) -> bool:
    """Check whether copying between these archives requires score-based sequence conversion."""
    old, new = language_of(source.family), language_of(target.family)
    return old is not new or new is not Language.SEQ


def transcribed(source: SoundArchive, old: SequenceSound) -> Score | None:
    """Record the sound's observed playback as a score.

    Returns:
        None for the shared JAudio1 effect engine or playback that reaches the tick limit without ending or looping.
    """
    if is_se_engine(source, old):
        return None

    banks = banks_of(source, old)
    player = sequence_player(source, old, voices=banks)
    performance = _performed(player)
    if performance.end is None and performance.loop is None:
        return None

    return score_of(performance, language_of(source.family))


def ported_to_seq(source: SoundArchive, old: SequenceSound, target: SoundArchive, label: str) -> Port | None:
    """Convert a sound to the target SEQ dialect. Return None if playback cannot be preserved."""
    score = transcribed(source, old)
    if score is None:
        return None

    dialect = DIALECTS[target.family]
    code = seq_code(score, dialect, label)
    if code is None:
        return None

    keys = sorted(code.programs, key=code.programs.__getitem__)
    try:
        bank = merged_bank(banks_of(source, old), keys)
    except UnsupportedError:
        return None

    bank = for_sdk(bank)
    played = Banks([Instruments(bank)])
    sdk = {(0, program): key for key, program in code.programs.items()}
    left_out = seq_left_out(dialect)
    if not _plays(score, code.sequence, label, played, code.tracks, sdk, left_out=left_out):
        return None

    return Port(code.sequence, label, bank, notes=score.notes + code.notes)


@dataclass(slots=True)
class JaiPort:
    """Hold generated JaiSeq code and its encoded bank files.

    paths maps destination child-track paths to source track numbers. instruments maps destination bank/program pairs
    to source pairs. bank contains the merged instruments before encoding.
    """

    sequence: JaiSequence
    label: str
    files: JaudioBank
    bank: Bank
    notes: list[str] = field(default_factory=list)
    paths: dict[tuple[int, ...], int] = field(default_factory=dict)
    instruments: dict[InstrumentKey, InstrumentKey] = field(default_factory=dict)


def ported_to_jaiseq(
    source: SoundArchive,
    old: SequenceSound,
    family: Family,
    label: str,
    numbers: tuple[int, int],
    wave_file: str,
    *,
    bank_version: int | None = None,
) -> JaiPort | None:
    """Convert a sound to JaiSeq and verify playback with the encoded bank.

    Args:
        numbers: Destination bank ID followed by wave-system ID.
        bank_version: IBNK version. None chooses the family's default.

    Returns:
        None if code generation or playback verification fails.
    """
    score = transcribed(source, old)
    if score is None:
        return None

    port = jaiseq_port(source, old, score, family, label, numbers, wave_file, bank_version=bank_version)
    if port is None:
        return None

    played = jaudio_banks.read_back(port.files, family)
    banks = NumberedBanks({numbers[0]}, lambda _: Instruments(played))
    tracks = {track_number(path): number for path, number in port.paths.items()}
    settings: dict[str, Any] = {"muted": []}
    if not _plays(score, port.sequence, label, banks, tracks, port.instruments, settings):
        return None

    return port


def jaiseq_port(
    source: SoundArchive,
    old: SequenceSound,
    score: Score,
    family: Family,
    label: str,
    numbers: tuple[int, int],
    wave_file: str,
    *,
    effect: EffectEntry | None = None,
    bank_version: int | None = None,
) -> JaiPort | None:
    """Build JaiSeq code and its bank without verifying playback.

    Args:
        numbers: Destination bank ID followed by wave-system ID.
        effect: Category setup for code embedded in the shared JAudio1 effect engine.
        bank_version: IBNK version. None chooses the family's default.

    Returns:
        None when the target code or bank cannot represent the score.
    """
    keys = score.instruments
    bank_number, system_id = numbers
    instruments = {key: (bank_number, index) for index, key in enumerate(keys)}
    try:
        bank = merged_bank(banks_of(source, old), keys)
        files = jaudio_banks.written(bank, family, bank_number, system_id, wave_file, version=bank_version)
    except (UnsupportedError, WriteError):
        return None

    own = {key: _own_envelope(bank, index) for index, key in enumerate(keys)}
    dialect = JAUDIO1 if family is Family.JAUDIO1 else JAUDIO2
    code = jaiseq_code(score, dialect, label, instruments, own, effect=effect)
    if code is None:
        return None

    picked = {new: key for key, new in instruments.items()}
    notes = [*score.notes, *code.notes, *files.warnings]
    return JaiPort(code.sequence, label, files, bank, notes, code.paths, picked)


def _own_envelope(bank: Bank, program: int) -> NoteEnvelope:
    found = bank.programs[program] if program < len(bank.programs) else None
    for key_region in found or ():
        for region in key_region.velocities:
            each = region.instrument
            return NoteEnvelope(each.attack, each.hold, each.decay, each.sustain, each.release)

    return NoteEnvelope()


def _plays(
    score: Score,
    sequence: AnySequence,
    label: str,
    banks: Banks,
    tracks: dict[int, int],
    instruments: dict[InstrumentKey, InstrumentKey],
    settings: Mapping[str, Any] | None = None,
    *,
    left_out: Collection[Setting] = (),
) -> bool:
    """Replay generated code. Treat decoding and playback errors as an unsuccessful conversion."""
    language = language_for(sequence)
    try:
        player = language.player(sequence, label, voices=banks, **(settings or {}))
        performance = _performed(player)
    except PysarCoreError:
        return False

    played = score_of(performance, _language_of_code(sequence), loop=score.loop)
    found = differences(score, played, tracks=tracks, instruments=instruments, left_out=left_out)
    return not found


def seq_left_out(dialect: Dialect) -> frozenset[Setting]:
    """List score controls that the target SEQ dialect cannot encode."""
    commands = {Setting.SURROUND: Opcode.SURROUND_PAN, Setting.FX_SEND: Opcode.FXSEND_A}
    return frozenset(setting for setting, opcode in commands.items() if not dialect.has(opcode))


def _performed(player: SequencePlayer) -> Performance:
    """Simulate playback with file-value checks and one repeated loop to capture crossing notes."""
    with file_values():
        return perform(player, loops=TRANSCRIBED_LOOPS, max_ticks=DEFAULT_MAX_TICKS)


def _language_of_code(sequence: AnySequence) -> Language:
    if not isinstance(sequence, JaiSequence):
        return Language.SEQ

    first = sequence.dialect.generation == 1
    return Language.JAUDIO1 if first else Language.JAUDIO2
