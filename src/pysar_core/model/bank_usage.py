"""Find which keys of which programs an archive's sequences play with a bank.

bank_usage() gathers it for one bank. Callers that want to spread the work use the parts: bank_users() lists the
sequence sounds that can play the bank, sound_keys() reads one sound's notes without playing it, and BankUsage.add()
counts them for the bank.

SEQ sounds play the banks of their bank slots. JAudio sequences pick banks by IBNK ID, so every sequence sound of a
JAudio archive can play any of its banks. A JAudio1 SE engine is read once for all of its sound effects.

A bank's usage is complete when every note known to play the bank is known down to its program. Some sounds have
notes that can play any bank, because their code takes the bank from the game or goes where the walk can't follow.
They don't make every bank incomplete. BankUsage lists them as uncertain instead. Notes of a known program with
unknown keys only leave that program incomplete.

Some game profiles say which ports the game sets from its own tables. Galaxy's remix notes take their key, instrument
and velocity from the Info remix table. A sound that reads such ports plays with the values the table holds.

These only read the archive. Callers that edit it from another thread must check its history state afterwards.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from pysar_core.errors import PysarCoreError, RenderError
from pysar_core.formats.jaudio import remix
from pysar_core.model import sources
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.items import Bank, SequenceSound, describe
from pysar_core.model.jaudio1.ids import categories_of, engine_file, place_of
from pysar_core.model.jaudio1.layout import layout_of
from pysar_core.model.jaudio1.sequences import dialect_of, scene_channels, se_engine
from pysar_core.model.jaudio_game.music import game_tables, group_of
from pysar_core.model.jaudio_game.profiles import PortPresets, game_profile
from pysar_core.model.wave_systems import numbered_banks
from pysar_core.platform import Family
from pysar_core.sequence import key_usage as seq_key_usage
from pysar_core.sequence.bytecode import Sequence
from pysar_core.sequence.commands import Command
from pysar_core.sequence.jaiseq import key_usage as jai_key_usage
from pysar_core.sequence.jaiseq.bytecode import Sequence as JaiSequence
from pysar_core.sequence.jaiseq.commands import Instruction, Opcode, Register
from pysar_core.sequence.jaiseq.jaudio1 import key_usage as jai1_key_usage
from pysar_core.sequence.jaiseq.jaudio1.se import SeEngine
from pysar_core.sequence.jaiseq.listing import reached
from pysar_core.sequence.jaiseq.registers import PORT_REGISTERS, U16
from pysar_core.sequence.jaiseq.registers import SpecialRegister as Special
from pysar_core.sequence.key_usage import KeyUsage, KeyUse
from pysar_core.sequence.languages import AnySequence

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

JAUDIO1 = 1
# Port values a sound can start with, one tuple of (port, value) pairs per way
Inputs = tuple[tuple[tuple[int, int], ...], ...]


@dataclass(slots=True)
class ProgramUse:
    """The sounds that play a program and the keys they play.

    sounds are indexes into the archive's sound list in ascending order. complete is False when some notes of the
    program have keys the code doesn't tell. Keys missing from keys may still play then.
    """

    sounds: list[int] = field(default_factory=list)
    keys: dict[int, KeyUse] = field(default_factory=dict)
    complete: bool = True


@dataclass(slots=True)
class BankUsage:
    """Played keys of a bank's programs, by program number.

    complete is False when some sounds couldn't be read or play notes with the bank whose program their code doesn't
    tell. Programs and keys missing from programs may still play then.

    uncertain lists the sounds with notes that can play any bank, as indexes in ascending order. Their code doesn't tell
    those notes' bank or can't be followed to them. The bank's usage leaves those notes out, also when it's complete.
    """

    programs: dict[int, ProgramUse] = field(default_factory=dict)
    complete: bool = True
    uncertain: list[int] = field(default_factory=list)

    def add(self, sound: int, keys: KeyUsage, slots: frozenset[int]) -> None:
        """Count the keys a sound plays in the bank.

        Args:
            sound: The sound's index in the archive's sound list. Add sounds in ascending order.
            slots: The bank numbers that play this bank. These are slots of the sound's bank list for SEQ sounds
                and IBNK IDs for JAudio.
        """
        if not keys.unknown.isdisjoint(slots):
            self.complete = False
        if keys.partial or None in keys.unknown:
            self.uncertain.append(sound)

        for (slot, number), played in keys.programs.items():
            if slot not in slots:
                continue

            program = self.programs.setdefault(number, ProgramUse())
            if not program.sounds or program.sounds[-1] != sound:
                program.sounds.append(sound)
            if (slot, number) in keys.unknown_keys:
                program.complete = False

            for key, use in played.items():
                known = program.keys.get(key)
                if known is None:
                    program.keys[key] = KeyUse(use.lowest, use.highest, use.notes)
                    continue

                known.lowest = min(known.lowest, use.lowest)
                known.highest = max(known.highest, use.highest)
                known.notes += use.notes


def bank_usage(archive: "SoundArchive", bank: Bank) -> BankUsage:
    """Find the keys each program of the bank plays in the archive's sequences."""
    usage = BankUsage()
    for index, sound, slots in bank_users(archive, bank):
        try:
            keys = sound_keys(archive, sound)
        except (PysarCoreError, ValueError):
            usage.complete = False
            continue

        usage.add(index, keys, slots)

    return usage


def bank_users(archive: "SoundArchive", bank: Bank) -> list[tuple[int, SequenceSound, frozenset[int]]]:
    """List the sequence sounds that can play the bank, with the bank numbers BankUsage.add() takes."""
    if capabilities_of(archive).archive_banks:
        numbers = frozenset(number for number, each in numbered_banks(archive).items() if each is bank)
        if not numbers:
            return []

        return [
            (index, sound, numbers) for index, sound in enumerate(archive.sounds) if isinstance(sound, SequenceSound)
        ]

    users = []
    for index, sound in enumerate(archive.sounds):
        if not isinstance(sound, SequenceSound):
            continue

        slots = frozenset(slot for slot, each in enumerate(sound.banks) if each is bank)
        if slots:
            users.append((index, sound, slots))

    return users


# A sound's code for code_keys(): a sequence, the command the sound starts at, its items' positions and the port
# inputs the game starts it with. For a sound of a JAudio1 SE engine it's the engine, the sound effect's entry, None
# and no inputs. The entry is None for the engine itself.
SoundCode = tuple[AnySequence | SeEngine, Command | None, dict[Any, int] | None, Inputs]
# Tokens from code_stamps()
CodeStamp = tuple[object, ...]


def code_stamps(archive: "SoundArchive", sounds: Iterable[SequenceSound]) -> list[CodeStamp | None]:
    """Return tokens that stay equal while the code each sound starts in is unchanged.

    A stamp holds the sequence's file and its raw data token, so it only compares within one opened archive.
    Sounds whose code sound_keys() would read from parsed contents or group files get None. That data can change
    without a new stamp.

    JAudio1 SE engines are decoded with the archive's sound effect categories. Their sounds' stamps hold those and
    the sound's place among them. Stamps of archives whose game profile reads ports from game tables hold those tables.
    """
    engine, token = None, None
    tables = _input_tables(archive)
    layout = layout_of(archive) if archive.family is Family.JAUDIO1 else None
    if layout is not None:
        engine = engine_file(layout)
        categories = categories_of(archive)
        channels = scene_channels(layout)
        counts = () if categories is None else tuple(categories.counts())
        token = (counts, None if channels is None else tuple(channels), dialect_of(layout).name)

    stamps: list[CodeStamp | None] = []
    for sound in sounds:
        file = sound.file
        if file is None or file.is_loaded or file.is_empty:
            stamps.append(None)
        elif engine is not None and file is engine:
            found = place_of(archive, sound)
            place = None if found is None else (found.category, found.index)
            stamps.append((file, file.snapshot(), sound.start_offset, token, place))
        else:
            stamps.append((file, file.snapshot(), sound.start_offset, tables))

    return stamps


def sound_keys(archive: "SoundArchive", sound: SequenceSound) -> KeyUsage:
    """Read the keys a sequence sound plays by bank number and program.

    Raises:
        PysarCoreError: If the sound's sequence can't be read.
    """
    return code_keys(sound_code(archive, sound))


def sound_code(archive: "SoundArchive", sound: SequenceSound) -> SoundCode:
    """Return the shared read-only code a sequence sound starts in, for code_keys().

    The parts stay the same objects while the sequence's file is unchanged, so callers can keep code_keys()
    results by them across edits of other parts of the archive. A JAudio1 SE engine's parts change with each edit.

    Raises:
        PysarCoreError: If the sound's sequence can't be read.
    """
    layout = layout_of(archive) if archive.family is Family.JAUDIO1 else None
    if layout is None or sound.file is None or sound.file is not engine_file(layout):
        sequence, start, positions = sources.placed_code_of(archive, sound)
        return sequence, start, positions, _inputs(archive, sound, sequence, start, positions)

    engine = se_engine(archive, layout, sound)
    found = place_of(archive, sound)
    if found is None or not found.is_effect:
        return engine, None, None, ()

    entry = engine.entry(found.category, found.index)
    if entry is None:
        raise RenderError(f"cannot read {describe(sound)}: its SE engine has no entry {found.category}/{found.index}")

    return engine, entry, None, ()


def code_keys(code: SoundCode, pause: Callable[[], None] | None = None) -> KeyUsage:
    """Read the keys code from sound_code() plays by bank number and program.

    Args:
        pause: Called now and then while a JAudio1 SE engine is read, which takes seconds. It can wait for more
            urgent work.
    """
    sequence, start, positions, inputs = code
    if isinstance(sequence, SeEngine):
        return jai1_key_usage.engine_key_usage(sequence, start, pause)

    assert start is not None
    if isinstance(sequence, Sequence):
        return seq_key_usage.key_usage(sequence, start, positions)

    assert isinstance(sequence, JaiSequence)
    if sequence.dialect.generation == JAUDIO1:
        return jai1_key_usage.key_usage(sequence, start, positions)

    return jai_key_usage.key_usage(sequence, start, positions, [dict(ways) for ways in inputs])


def _input_tables(archive: "SoundArchive") -> bytes | None:
    """Return the game tables the profile's port inputs come from, as stored. None if there are none."""
    profile = game_profile(archive) if archive.family is Family.JAUDIO2 else None
    if profile is None or not any(rule.remix for rule in profile.port_presets):
        return None

    tables = game_tables(archive)
    found = None if tables is None else tables.remix()
    return None if found is None else remix.write(found)


def _inputs(
    archive: "SoundArchive", sound: SequenceSound, sequence: AnySequence, start: Command, positions: dict[Any, int]
) -> Inputs:
    """Return the port values the game's tables start a JAudio2 sound with, or no inputs if they don't tell."""
    profile = game_profile(archive) if archive.family is Family.JAUDIO2 else None
    rules = [] if profile is None else [rule for rule in profile.port_presets if rule.remix is not None]
    if not rules or not isinstance(sequence, JaiSequence):
        return ()

    reads = _ports_read(sequence, start, positions)
    group = group_of(archive, sound)
    for rule in rules:
        if rule.reads <= reads and (not rule.groups or group in rule.groups):
            return _remix_inputs(archive, rule)

    return ()


def _remix_inputs(archive: "SoundArchive", rule: PortPresets) -> Inputs:
    """Return each key, instrument and velocity of the remix table's melodies on the rule's ports.

    Any melody track can play, so every one counts. Note lengths don't change keys and stay unknown.
    """
    assert rule.remix is not None
    key_port, instrument_port, _, velocity_port = rule.remix
    tables = game_tables(archive)
    found = None if tables is None else tables.remix()
    if found is None:
        return ()

    ways = {
        ((key_port, key.key & U16), (instrument_port, track.instrument & U16), (velocity_port, key.velocity & U16))
        for melody in found.melodies
        for track in melody.tracks
        for key in track.keys
        if key.plays
    }
    return tuple(sorted(ways))


def _ports_read(sequence: JaiSequence, start: Command, positions: dict[Any, int]) -> frozenset[int]:
    """Return the ports a JAudio2 sound's tracks read."""
    ports: set[int] = set()
    for item in reached(sequence, start, positions):
        if not isinstance(item, Instruction):
            continue

        port = item.operands[0] if item.operands else None
        if item.opcode == Opcode.READ_PORT and isinstance(port, int):
            ports.add(port)

        for operand in item.operands:
            if isinstance(operand, Register) and operand.number in PORT_REGISTERS:
                ports.add(operand.number - Special.PORTS)

    return frozenset(ports)


__all__ = [
    "BankUsage",
    "CodeStamp",
    "Inputs",
    "ProgramUse",
    "SoundCode",
    "bank_usage",
    "bank_users",
    "code_keys",
    "code_stamps",
    "sound_code",
    "sound_keys",
]
