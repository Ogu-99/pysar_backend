"""Copy JAudio2 sequence code and its bank dependencies between archives.

copied() remaps bank numbers and verifies playback before returning a copy plan. add_copies() applies that plan to the
target archive. Copying requires statically known bank selections and enough unused bank and wave-system IDs.
"""

import struct
from dataclasses import dataclass, field, replace

from pysar_core.errors import PysarCoreError, UnsupportedError
from pysar_core.formats import FileKind
from pysar_core.formats.jaudio import ibnk0, wsys
from pysar_core.model import SoundArchive, sources
from pysar_core.model.files import Serialized, SoundFile, WaveArchive
from pysar_core.model.items import Bank, SequenceSound
from pysar_core.model.jaudio2 import loading
from pysar_core.model.wave_systems import numbered_banks
from pysar_core.pasting import jaudio_targets
from pysar_core.pasting.jaiseq_syntax import items_copied
from pysar_core.pasting.porting import _performed, transcribed
from pysar_core.pasting.score_comparing import differences
from pysar_core.pasting.scores import Language, Score, score_of
from pysar_core.platform import Family
from pysar_core.playback.sequences import banks_of
from pysar_core.rendering.instruments import Banks, Instruments, NumberedBanks
from pysar_core.sequence.commands import Command, Data
from pysar_core.sequence.jaiseq import Instruction, Item, JumpTable, Opcode, Register, Sequence
from pysar_core.sequence.jaiseq.listing import reached
from pysar_core.sequence.jaiseq.registers import SpecialRegister
from pysar_core.sequence.languages import language_for

BANK_NUMBER_OFFSET = 8
BANK_NUMBER_FORMAT = ">I"
BANK_SHIFT = 8
PROGRAM_MASK = 0xFF
# Operand index of the written register for each opcode.
WRITES_REGISTER: dict[int, int] = {
    Opcode.REG_LOAD: 0,
    Opcode.REG: 1,
    Opcode.REG_I: 1,
    Opcode.REG_UNI: 1,
    Opcode.REG_TBL_LOAD: 1,
    Opcode.READ_PORT: 1,
    Opcode.PARENT_READ_PORT: 1,
    Opcode.CHILD_READ_PORT: 1,
}
LABEL = "start"


@dataclass(slots=True)
class CopiedBank:
    bank: Bank
    number: int
    system_id: int


@dataclass(slots=True)
class JaiCopy:
    """Hold copied code and an old-to-new bank-number mapping with its required bank copies."""

    sequence: Sequence
    label: str
    numbers: dict[int, int]
    banks: list[CopiedBank] = field(default_factory=list)


def copies(source: SoundArchive, target: SoundArchive) -> bool:
    jaudio2 = Family.JAUDIO2
    return source.family is jaudio2 and target.family is jaudio2 and source is not target


def copied(source: SoundArchive, old: SequenceSound, target: SoundArchive) -> JaiCopy | None:
    """Prepare a verified copy plan. Return None when code or bank dependencies cannot be copied safely."""
    sequence, start = sources.code_of(source, old)
    if not isinstance(sequence, Sequence):
        return None

    items = reached(sequence, start)
    kept = [item for item in sequence.commands if item in items]
    picked = _banks_picked(kept)
    score = transcribed(source, old)
    if picked is None or score is None:
        return None

    played = {note.instrument[0] for track in score.tracks.values() for note in track.notes}
    old_banks = numbered_banks(source)
    wanted = sorted((picked | played) & old_banks.keys())
    numbers = _new_numbers(target, wanted)
    if numbers is None:
        return None

    copies_of = items_copied(kept)
    first = copies_of[id(start)]
    assert isinstance(first, Command)
    renumbered = [_renumbered(copies_of[id(item)], numbers) for item in kept]

    head = Instruction(Opcode.JMP, (first,))
    code = Sequence([head, *renumbered], {LABEL: head}, sequence.dialect)
    systems = _new_system_ids(target, len(wanted))
    if systems is None:
        return None

    made = [
        CopiedBank(old_banks[number], numbers[number], system) for number, system in zip(wanted, systems, strict=True)
    ]
    if not _readable(target, [each.bank for each in made]):
        return None

    port = JaiCopy(code, LABEL, numbers, made)
    return port if _plays_alike(score, banks_of(source, old), port) else None


def _readable(target: SoundArchive, banks: list[Bank]) -> bool:
    wanted = jaudio_targets.bank_version(target)
    if wanted != ibnk0.VERSION:
        return True

    serialized = Serialized()
    for bank in banks:
        if bank.file is None or bank.file.is_empty:
            return False

        try:
            if ibnk0.version_of(serialized.data(bank.file)) != wanted:
                return False
        except PysarCoreError:
            return False

    return True


def add_copies(target: SoundArchive, port: JaiCopy, name: str) -> None:
    """Add copied banks and wave files to the target archive. Call within the caller's edit group."""
    serialized = Serialized()
    for each in port.banks:
        bank = each.bank
        if bank.file is None or bank.wave_system is None:
            raise UnsupportedError(f"bank {bank.name!r} is missing its bank file or wave system")

        data = bytearray(serialized.data(bank.file))
        struct.pack_into(BANK_NUMBER_FORMAT, data, BANK_NUMBER_OFFSET, each.number)
        system = wsys.read(serialized.data(bank.wave_system))
        bank_name = target.free_name(Bank(None, None), f"{name}_{each.number}")
        folder = jaudio_targets.wave_folder(target)
        wave_archives = []
        groups = []
        for index, group in enumerate(system.groups):
            file_name = f"{bank_name}_{index}.aw"
            old = next((each for each in bank.wave_archives if _named(each, group.name)), None)
            held = b"" if old is None else bytes(serialized.data(old))
            wave_archives.append(
                WaveArchive(
                    held,
                    name=file_name.removesuffix(".aw"),
                    external_path=f"{folder}/{file_name}",
                    declared=loading.declared(FileKind.WAVE_ARCHIVE, target.platform),
                )
            )
            groups.append(replace(group, name=file_name))

        new_system = replace(system, wsys_id=each.system_id, groups=groups)
        system_file = SoundFile(wsys.write(new_system))

        # IBNK version zero also appears in JAudio2 archives such as Mario Kart: Double Dash.
        kind = loading.declared(FileKind.BANK, target.platform)
        bank_file = SoundFile(bytes(data), declared=kind)
        target.add(system_file)
        target.add(bank_file)
        for wave_archive in wave_archives:
            target.add(wave_archive)

        target.add(Bank(bank_name, bank_file, wave_archives, wave_system=system_file))


def _named(wave_archive: WaveArchive, name: str) -> bool:
    path = wave_archive.external_path or ""
    return path.rsplit("/", 1)[-1].casefold() == name.casefold()


def _banks_picked(items: list[Item]) -> set[int] | None:
    picked: set[int] = set()
    for item in items:
        if not isinstance(item, Instruction):
            continue

        opcode, operands = item.opcode, item.operands
        if opcode == Opcode.BANK_PRG:
            value = operands[0] if operands else None
            if not isinstance(value, int):
                return None

            picked.add(value >> BANK_SHIFT)
        elif opcode == Opcode.BANK:
            value = operands[0] if operands else None
            if not isinstance(value, int):
                return None

            picked.add(value)
        elif opcode in WRITES_REGISTER:
            register = operands[WRITES_REGISTER[opcode]]
            if register == SpecialRegister.BANK or isinstance(register, Register):
                return None

    return picked


def _renumbered(item: object, numbers: dict[int, int]) -> Command | Data | JumpTable:
    if isinstance(item, Instruction) and item.opcode == Opcode.BANK_PRG:
        value = item.operands[0]
        assert isinstance(value, int)
        bank, program = value >> BANK_SHIFT, value & PROGRAM_MASK
        bank = numbers.get(bank, bank)
        item.operands = (bank << BANK_SHIFT | program, *item.operands[1:])
    elif isinstance(item, Instruction) and item.opcode == Opcode.BANK:
        value = item.operands[0]
        assert isinstance(value, int)
        item.operands = (numbers.get(value, value), *item.operands[1:])

    assert isinstance(item, Command | Data | JumpTable)
    return item


def _new_numbers(target: SoundArchive, banks: list[int]) -> dict[int, int] | None:
    taken = set(numbered_banks(target))
    free = [number for number in range(jaudio_targets.MAX_BANK_NUMBER + 1) if number not in taken]
    if len(free) < len(banks):
        return None

    return dict(zip(banks, free, strict=False))


def _new_system_ids(target: SoundArchive, count: int) -> list[int] | None:
    taken = set()
    serialized = Serialized()
    for file in target.files:
        if file.kind is FileKind.WAVE_SYSTEM and not file.is_empty:
            try:
                taken.add(wsys.read(serialized.data(file)).wsys_id)
            except PysarCoreError:
                continue

    free = [each for each in range(jaudio_targets.MAX_SYSTEM_ID + 1) if each not in taken]
    return free[:count] if len(free) >= count else None


def _plays_alike(score: Score, banks: Banks, port: JaiCopy) -> bool:
    numbers = {new: old_number for old_number, new in port.numbers.items()}

    def instruments(number: int) -> Instruments:
        found = banks.bank(numbers[number])
        if found is None:
            raise UnsupportedError(f"source bank {numbers[number]!r} is unavailable")

        return found

    renumbered = NumberedBanks(set(numbers), instruments)
    try:
        player = language_for(port.sequence).player(port.sequence, port.label, voices=renumbered, muted=[])
        played = score_of(_performed(player), Language.JAUDIO2, loop=score.loop)
    except PysarCoreError:
        return False

    picked = {(port.numbers.get(bank, bank), program): (bank, program) for bank, program in score.instruments}
    tracks = {number: number for number in played.tracks}
    return not differences(score, played, tracks=tracks, instruments=picked)
