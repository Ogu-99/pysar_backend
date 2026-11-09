"""Convert archive sequences and instruments to formats used by music tools.

Export functions resolve an archive sound or bank before calling the MIDI and instrument converters. Imports update
archive items through undoable edits. MIDI import selects the archive's sequence language and dialect.

prepare_soundfont() separates sample encoding from the model edit. Its result checks the bank's file identity and
archive target before applying the replacement. Callers must synchronize archive access during that final step.
"""

from collections.abc import Collection
from dataclasses import dataclass, replace

from pysar_core.binary import Buffer
from pysar_core.convert.downloadable_sounds import from_dls, to_dls
from pysar_core.convert.midi import from_midi, to_midi
from pysar_core.convert.midi.jaiseq import from_midi as from_jaiseq_midi
from pysar_core.convert.soundfont import DEFAULT_BANK_NAME, ImportedBank, from_soundfont, to_soundfont
from pysar_core.errors import EditError, RenderError
from pysar_core.formats import riff
from pysar_core.formats.nw4r.rwav import FORMAT_ADPCM
from pysar_core.formats.support import Target
from pysar_core.model import SoundArchive, provenance, sources
from pysar_core.model.edit_checks import contains
from pysar_core.model.families import archive_format, language_of_archive, player_settings
from pysar_core.model.files import SoundFile
from pysar_core.model.items import Bank, SequenceSound, Sound, describe
from pysar_core.model.sequence_code import shared_code
from pysar_core.model.sequence_files import replace_sequence
from pysar_core.model.wave_systems import numbered_banks
from pysar_core.rendering.instruments import Instruments
from pysar_core.sequence.bytecode import Sequence
from pysar_core.sequence.jaiseq.language import JaiSeqLanguage
from pysar_core.sequence.languages import AnySequence, seq_language
from pysar_core.sequence.playing import DEFAULT_MAX_TICKS
from pysar_core.sounds import BankFiles, sound_formats


def sound_to_midi(archive: SoundArchive, sound: Sound | str | int, *, max_ticks: int = DEFAULT_MAX_TICKS) -> bytes:
    """Export a sequence sound with the archive's initial playback settings.

    Loop markers surround one pass through the loop. Use playback.sequences.variation_to_midi() for overrides.

    Args:
        max_ticks: Stop playback after this many sequence ticks.
    """
    sound = sources.find_sound(archive, sound)
    if not isinstance(sound, SequenceSound):
        raise RenderError(f"cannot export MIDI from {describe(sound)}: expected a sequence sound")

    # JaiSeq opens its own tracks instead of using an archive allocation mask.
    sequence, start = sources.code_of(archive, sound)
    tracks = sound.track_flags if isinstance(sequence, Sequence) else None
    return to_midi(
        shared_code(archive, sound, sequence),
        start,
        tracks=tracks,
        name=sound.name,
        max_ticks=max_ticks,
        player_settings=player_settings(archive, sound),
    )


def import_midi(archive: SoundArchive, sound: SequenceSound | str, midi: Buffer) -> None:
    """Replace a sound's sequence with MIDI playback in one undoable edit.

    The converted sequence uses the archive's target format. MIDI programs select instruments from the sound's banks.
    """
    found = sources.find_sound(archive, sound)
    if not isinstance(found, SequenceSound):
        raise EditError(f"cannot import MIDI into {describe(found)}: expected a sequence sound")

    replace_sequence(archive, found, midi_sequence(archive, midi))


def midi_sequence(archive: SoundArchive, midi: Buffer) -> AnySequence:
    """Decode MIDI into the sequence language and dialect used by the archive."""
    language = language_of_archive(archive)
    if isinstance(language, JaiSeqLanguage):
        # JaiSeq programs use IBNK IDs. Prefer bank zero when the archive has it.
        bank_ids = numbered_banks(archive)
        bank = 0 if not bank_ids or 0 in bank_ids else min(bank_ids)
        return from_jaiseq_midi(midi, dialect=language.dialect, bank=bank)

    return from_midi(midi, dialect=seq_language(archive.family).dialect)


def bank_to_dls(archive: SoundArchive, bank: Bank | str, *, programs: Collection[int] | None = None) -> bytes:
    """Encode a bank and its samples as DLS Level 2.

    Args:
        programs: The program numbers to write, None for all. Only their samples are written.
    """
    bank = sources.find_bank(archive, bank)
    instruments = _with_programs(sources.instruments_of(archive, bank), programs)
    return to_dls(instruments, name=bank.name or DEFAULT_BANK_NAME)


def bank_to_soundfont(archive: SoundArchive, bank: Bank | str, *, programs: Collection[int] | None = None) -> bytes:
    """Encode a bank and its samples as SoundFont 2.

    Args:
        programs: The program numbers to write, None for all. Only their samples are written.
    """
    bank = sources.find_bank(archive, bank)
    instruments = _with_programs(sources.instruments_of(archive, bank), programs)
    return to_soundfont(instruments, name=bank.name or DEFAULT_BANK_NAME)


def _with_programs(instruments: Instruments, programs: Collection[int] | None) -> Instruments:
    if programs is None:
        return instruments

    bank = instruments.bank
    kept = [program if number in programs else None for number, program in enumerate(bank.programs)]
    return Instruments(replace(bank, programs=kept))


def import_soundfont(
    archive: SoundArchive,
    bank: Bank | str,
    soundfont: Buffer,
    *,
    sample_format: int = FORMAT_ADPCM,
    closely: bool = False,
) -> list[str]:
    """Replace a bank from SoundFont or DLS data in one undoable edit.

    Shared wave archives are left intact. The replacement gets its own samples in the archive's target format.

    Args:
        closely: Use the slower DSP ADPCM search for lower encoding error.

    Returns:
        Warnings about source features the target bank cannot reproduce.
    """
    prepared = prepare_soundfont(archive, bank, soundfont, sample_format=sample_format, closely=closely)
    return prepared.apply()


@dataclass(frozen=True, eq=False, slots=True)
class PreparedSoundFont:
    """Hold converted bank files until the caller can apply an archive edit."""

    archive: SoundArchive
    bank: Bank
    file: SoundFile
    target: Target
    files: BankFiles
    warnings: tuple[str, ...]
    kind: str

    @property
    def current(self) -> bool:
        """Check bank membership and file identity against the original target."""
        archive, file = self.archive, self.file
        stored = self.bank.file is file and not file.is_external
        in_archive = contains(archive.banks, self.bank)
        return stored and in_archive and archive.target == self.target

    def apply(self) -> list[str]:
        """Apply the prepared replacement as one edit and return conversion warnings.

        Raises:
            EditError: If the bank's file or the archive target changed during preparation.
        """
        archive, bank = self.archive, self.bank
        if not self.current:
            raise EditError(f"archive changed since {self.kind} preparation for {describe(bank)}")

        store = archive_format(archive.family, archive.platform).replace_with_waves
        with archive.history.edit(f"Import a {self.kind} into {describe(bank)}"):
            store(archive, self.file, self.files.bank, self.files.waves)
            provenance.forget_instruments(archive, bank)

        return list(self.warnings)


def prepare_soundfont(
    archive: SoundArchive,
    bank: Bank | str,
    soundfont: Buffer,
    *,
    sample_format: int = FORMAT_ADPCM,
    closely: bool = False,
) -> PreparedSoundFont:
    """Prepare a SoundFont or DLS replacement without changing the archive.

    The bank's file and archive target are captured before decoding and sample encoding begin. No later reads touch
    the archive. Call apply() on the result when archive edits are safe.

    Args:
        closely: Use the slower DSP ADPCM search for lower encoding error.

    Raises:
        EditError: If the bank has no internal file to replace.
    """
    bank = sources.find_bank(archive, bank)
    file, target = bank.file, archive.target
    if file is None or file.is_external:
        raise EditError(f"cannot replace instruments in {describe(bank)}: no internal bank file")

    imported, kind = _imported(soundfont)
    write_bank = sound_formats(target.family, target.platform).write_bank
    files = write_bank(imported.bank, target, sample_format=sample_format, closely=closely)
    warnings = (*imported.warnings, *files.warnings)
    return PreparedSoundFont(archive, bank, file, target, files, warnings, kind)


def _imported(data: Buffer) -> tuple[ImportedBank, str]:
    if riff.form_type(data) == b"DLS ":
        return from_dls(data), "DLS file"

    return from_soundfont(data), "SoundFont"
