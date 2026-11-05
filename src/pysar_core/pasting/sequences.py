"""Copy a sequence sound and its banks into another archive.

played_code() extracts reachable commands and records their original performance. paste_sequence() writes that code
with the programs and waves it uses. translation handles differences between SEQ dialects before the copy.
"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from pysar_core.errors import EditError, UnsupportedError, WriteError
from pysar_core.kind_changes.new_sounds import Encoding, NewSound
from pysar_core.model import SoundArchive, bank_edits, sequence_files, sources
from pysar_core.model.families import archive_format
from pysar_core.model.files import SoundFile
from pysar_core.model.items import Bank, GroupFile, SequenceSound, describe
from pysar_core.model.wave_archive_numbers import wave_archives_named_by
from pysar_core.platform import Family
from pysar_core.rendering.instruments import Banks, Instruments
from pysar_core.sequence.bytecode import Sequence
from pysar_core.sequence.commands import (
    FIRST_TRACK,
    AllocTrack,
    Command,
    Data,
    Jump,
    Opcode,
    OpenTrack,
    Random,
    Simple,
    ends_flow,
)
from pysar_core.sequence.dialect import DIALECTS, Dialect
from pysar_core.sequence.events import Event, NoteOn
from pysar_core.sequence.languages import language_for
from pysar_core.sequence.playing import DEFAULT_MAX_TICKS, perform
from pysar_core.sounds import BankFiles, Instrument, sound_formats
from pysar_core.sounds import banks as sound_banks
from pysar_core.sounds.programs import with_instruments
from pysar_core.sounds.waves import DecodedWaves

DEFAULT_LABEL = "SEQ"

COMPARED_LOOPS = 1

FIRST_BANK = 0


@dataclass(slots=True)
class Played:
    """Keep target-dialect code beside its source performance and bank slots.

    Commands can be borrowed from a decoded sequence. Copy them before editing. Missing banks retain their slots.
    """

    code: Sequence
    label: str

    instruments: list[Instruments | None]

    events: list[Event]


def played_code(
    source: SoundArchive, old: SequenceSound, label: str, dialect: Dialect, *, first: bool = False
) -> Played:
    """Extract the sound's reachable code and record its source performance.

    Args:
        dialect: Target dialect for the returned code. Events are performed in the source dialect.
        first: Move the entry command to the beginning for formats without entry offsets.
    """
    sequence, start = sources.sequence_of(source, old)
    commands = _reachable(sequence.commands, start)
    labelled: Command = start
    if old.track_flags != FIRST_TRACK:
        labelled = AllocTrack(tracks=old.track_flags)
        commands.insert(commands.index(start), labelled)

    if first:
        commands = _from_start(commands, labelled, start)

    code = Sequence(commands, {label: labelled}, dialect)
    instruments = [None if bank is None else sources.instruments_of(source, bank) for bank in old.banks]
    # Interpret the source commands before applying the destination dialect's translation rules.
    events = performed(replace(code, dialect=sequence.dialect), label, instruments)
    return Played(code, label, instruments, events)


def paste_sequence(
    target: SoundArchive,
    old: SequenceSound,
    played: Played,
    settings: dict[str, Any],
    encoding: Encoding,
    *,
    exact: bool = False,
) -> NewSound | None:
    """Add converted files and banks for a copied sequence sound.

    Returns:
        The unregistered sound and its new files. None means bank conversion failed before any archive edits.
        With exact=True even approximate bank conversions are rejected.
    """
    written = _written_banks(target, played, encoding, exact=exact)
    if written is None:
        return None

    new_banks: list[Bank | None] = []
    files: list[GroupFile] = []
    notes: list[str] = []
    for number, bank_files in enumerate(written):
        bank = None
        if bank_files is not None:
            name = _bank_name(target, old, number)
            bank, added = _added_bank(target, bank_files, name)
            files += added
            notes += [f"{describe(bank)}: {each}" for each in bank_files.warnings]

        new_banks.append(bank)

    data, label = sequence_files.sequence_file_data(target, played.code, played.label)
    file = SoundFile(data)
    target.add(file)
    start_offset, track_flags = sequence_files.label_start(target, file, label)
    sound = SequenceSound(
        **settings,
        file=file,
        banks=_trimmed(new_banks),
        start_offset=start_offset,
        track_flags=track_flags,
        channel_priority=old.channel_priority,
        release_priority_fix=old.release_priority_fix,
    )
    return NewSound(sound, [file, *files], notes=notes)


def paste_one_bank(
    target: SoundArchive,
    old: SequenceSound,
    code: Sequence,
    label: str,
    bank: sound_banks.Bank,
    settings: dict[str, Any],
    encoding: Encoding,
    *,
    exact: bool = False,
) -> NewSound | None:
    """Add a SEQ file and its single converted bank.

    Returns:
        The unregistered sound and its new files. None means bank conversion failed before any archive edits.
        With exact=True even approximate bank conversions are rejected.
    """
    write_bank = sound_formats(target.family, target.platform).write_bank
    try:
        bank_files = write_bank(bank, target.target, sample_format=encoding.sample_format)
    except (UnsupportedError, WriteError):
        return None

    if bank_files.warnings and (exact or not bank_files.close):
        return None

    new_bank, files = _added_bank(target, bank_files, _bank_name(target, old, FIRST_BANK))
    notes = [f"{describe(new_bank)}: {each}" for each in bank_files.warnings]
    data, label = sequence_files.sequence_file_data(target, code, label)
    file = SoundFile(data)
    target.add(file)
    start_offset, track_flags = sequence_files.label_start(target, file, label)
    sound = SequenceSound(
        **settings,
        file=file,
        banks=[new_bank],
        start_offset=start_offset,
        track_flags=track_flags,
        channel_priority=old.channel_priority,
        release_priority_fix=old.release_priority_fix,
    )
    return NewSound(sound, [file, *files], notes=notes)


def program_usage(played: Played) -> dict[int, set[int] | None] | None:
    """Find programs reachable through commands or observed notes.

    Returns:
        Program numbers by bank. A None value keeps every program in that bank.
        A None result keeps every bank because a variable selects the bank number.
    """

    static: set[int] | None = set()
    selected = {FIRST_BANK}
    for command in played.code.commands:
        if not isinstance(command, Simple):
            continue

        if command.opcode == Opcode.PRG:
            static = _with_argument(static, command.argument)
        elif command.opcode == Opcode.BANK_SELECT:
            numbers = _with_argument(set(), command.argument)
            if numbers is None:
                return None

            selected |= numbers

    notes = [event for event in played.events if isinstance(event, NoteOn)]
    if static is None:
        return dict.fromkeys(selected | {note.bank for note in notes})

    banks = {number: set(static) for number in selected}
    for note in notes:
        banks.setdefault(note.bank, set()).add(note.program)

    return dict(banks)


def starts_first(target: SoundArchive) -> bool:
    """Return whether sequence files require their entry command at offset zero."""
    return target.family is Family.NITRO


def label_of(old: SequenceSound) -> str:
    """Use the sound name as a label when it is a valid identifier."""
    name = old.name
    return name if name and name.isidentifier() else DEFAULT_LABEL


def dialect_of(target: SoundArchive) -> Dialect:
    """Choose the SEQ dialect required by the destination archive."""
    return DIALECTS[target.family]


def performed(code: Sequence, label: str, instruments: list[Instruments | None]) -> list[Event]:
    """Record sequence events through one loop repeat or the player tick limit."""
    player = language_for(code).player(code, label, voices=Banks(instruments))
    return perform(player, loops=COMPARED_LOOPS, max_ticks=DEFAULT_MAX_TICKS).events


def _reachable(commands: list[Command | Data], start: Command) -> list[Command | Data]:
    """Follow control flow from start while preserving the original file order."""
    positions = {id(command): index for index, command in enumerate(commands)}
    reached: set[int] = set()
    pending = [start]
    while pending:
        index = positions[id(pending.pop())]
        while index < len(commands):
            command = commands[index]
            if id(command) in reached or isinstance(command, Data):
                break

            reached.add(id(command))
            if isinstance(command, Jump | OpenTrack) and command.target is not None:
                pending.append(command.target)

            if ends_flow(command):
                break

            index += 1

    return [command for command in commands if id(command) in reached]


def _from_start(commands: list[Command | Data], labelled: Command, start: Command) -> list[Command | Data]:
    """Rotate code to its entry point and preserve fallthrough across the split."""
    index = commands.index(labelled)
    if not index:
        return commands

    before, after = commands[:index], commands[index:]
    last, end = before[-1], after[-1]
    if isinstance(last, Command) and not ends_flow(last):
        before.append(Jump(target=start))

    if isinstance(end, Command) and not ends_flow(end):
        after.append(Simple(Opcode.FIN))

    return after + before


def _with_argument(numbers: set[int] | None, argument: object) -> set[int] | None:
    if numbers is None:
        return None

    if isinstance(argument, int):
        return numbers | {argument}

    if isinstance(argument, Random):
        minimum, maximum = sorted((argument.minimum, argument.maximum))
        return numbers | set(range(minimum, maximum + 1))

    return None


def _written_banks(
    target: SoundArchive, played: Played, encoding: Encoding, *, exact: bool
) -> list[BankFiles | None] | None:
    """Encode every required bank before making archive edits."""
    usage = program_usage(played)
    write_bank = sound_formats(target.family, target.platform).write_bank
    written: list[BankFiles | None] = []
    for number, instruments in enumerate(played.instruments):
        programs = usage.get(number, set()) if usage is not None else None

        unused = instruments is None or programs == set()
        # Wii requires its first bank even when the sequence never plays a note.
        if unused and number != FIRST_BANK:
            written.append(None)
            continue

        pruned = sound_banks.Bank([], DecodedWaves([]))
        if instruments is not None:
            pruned = _pruned(instruments.bank, programs)

        try:
            files = write_bank(pruned, target.target, sample_format=encoding.sample_format)
        except (UnsupportedError, WriteError):
            return None

        if files.warnings and (exact or not files.close):
            return None

        written.append(files)

    return written


def _added_bank(target: SoundArchive, written: BankFiles, name: str | None) -> tuple[Bank, list[GroupFile]]:
    bank = bank_edits.add_bank(target, name)
    file = bank.file
    if file is None:
        raise EditError(f"bank {bank.name!r} has no file after creation")

    archive_format(target.family, target.platform).replace_with_waves(target, file, written.bank, written.waves)
    named = [target.wave_archives[number] for number in wave_archives_named_by(file)]
    return bank, [file, *named]


def _pruned(bank: sound_banks.Bank, programs: set[int] | None) -> sound_banks.Bank:
    """Copy the selected programs and compact their wave numbers."""
    kept = [program if programs is None or number in programs else None for number, program in enumerate(bank.programs)]
    while kept and kept[-1] is None:
        kept.pop()

    used: set[int] = set()
    for program in kept:
        if program is not None:
            with_instruments(program, _collecting(used))

    numbers = {old: new for new, old in enumerate(sorted(used))}

    def renumbered(instrument: Instrument) -> Instrument:
        return replace(instrument, wave=numbers[instrument.wave])

    remapped = [None if program is None else with_instruments(program, renumbered) for program in kept]
    waves = DecodedWaves([bank.waves.audio(number) for number in sorted(used)])
    return sound_banks.Bank(remapped, waves)


def _collecting(used: set[int]) -> Callable[[Instrument], Instrument]:

    def collect(instrument: Instrument) -> Instrument:
        used.add(instrument.wave)
        return instrument

    return collect


def _bank_name(target: SoundArchive, old: SequenceSound, number: int) -> str | None:
    if old.name is None:
        return None

    name = f"BANK_{old.name}" if number == 0 else f"BANK_{old.name}_{number}"
    return target.free_name(Bank(None, None), name)


def _trimmed(banks: list[Bank | None]) -> list[Bank | None]:
    while len(banks) > 1 and banks[-1] is None:
        banks = banks[:-1]

    return banks
