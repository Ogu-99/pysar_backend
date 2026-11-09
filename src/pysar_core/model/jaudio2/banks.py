"""Replace JAudio2 banks together with their wave data.

Bank replacement preserves the bank number and existing wave-system slots. The archive history records the bank and
companion changes as one edit.
"""

import dataclasses
import math
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from pysar_core.errors import EditError
from pysar_core.formats import FileKind
from pysar_core.formats.jaudio import ibnk, ibnk0, ibnks, wsys
from pysar_core.model.edit_checks import contains
from pysar_core.model.files import Serialized, SoundFile, WaveArchive
from pysar_core.model.items import Bank, describe
from pysar_core.model.jaudio2.layout import WAVE_FOLDER
from pysar_core.model.jaudio2.loading import GROUP_NUMBER, declared
from pysar_core.sounds import oscillators
from pysar_core.sounds.jaudio2_writing import SEMITONE, split_waves

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

FIRST_GROUP = "{}" + GROUP_NUMBER + "0.aw"
SAMPLE_CELL = 3
NEW_BANK_NAME = "BANK"


def replace_with_waves(archive: "SoundArchive", file: SoundFile, data: bytes, waves: bytes) -> None:
    bank = next((each for each in archive.banks if each.file is file), None)
    if bank is None:
        raise EditError("cannot replace bank waves for a file that no bank in the archive uses")

    system_data, wave_data = split_waves(waves)
    system = wsys.read(system_data)
    if len(system.groups) != 1:
        raise EditError(f"cannot replace bank waves with {len(system.groups)!r} wave-system groups, expected 1")

    old_system = _system_of(bank)
    old_data = None if file.is_empty else Serialized().data(file)
    bank_id = 0 if old_data is None else ibnk.bank_number(old_data)
    version = ibnk.VERSION if old_data is None else ibnk0.version_of(old_data)
    new = ibnk.read(data)
    new.bank_id = bank_id
    system_id = old_system.wsys_id if old_system is not None else bank_id
    for region in _velocity_regions(new):
        region.wsys_id = system_id

    with archive.history.edit(f"Give {describe(bank)} new waves"):
        first = _first_wave_archive(archive, bank)
        name = PurePosixPath(first.external_path or "").name
        group = wsys.WaveGroup(name, system.groups[0].waves)
        system.groups = [group]
        if old_system is not None:
            system.groups += [wsys.WaveGroup(each.name, []) for each in old_system.groups[1:]]

        system.scenes = system.scenes[:1] + [wsys.Scene() for _ in system.groups[1:]]
        system.wsys_id = system_id
        if old_system is not None and old_system.wave_table_size:
            ids = [each.wave_id for each in system.scenes[0].cdf]
            needed = 1 + max(ids, default=-1)
            system.wave_table_size = max(old_system.wave_table_size, needed)

        if version == ibnk0.VERSION:
            _drum_numbers_play_drum_sets(new, system)
            stored = ibnk0.write(ibnks.as_version_0(new))
        else:
            stored = ibnk.write(new)

        archive.replace_file_data(file, stored)
        _store_system(archive, bank, wsys.write(system))
        archive.replace_file_data(first, wave_data)


def _system_of(bank: Bank) -> wsys.Wsys | None:
    file = bank.wave_system
    if file is None or file.is_empty:
        return None

    contents = file.peek_contents()
    return contents if isinstance(contents, wsys.Wsys) else None


def _drum_numbers_play_drum_sets(bank: ibnk.Ibnk, system: wsys.Wsys) -> None:
    """Turn the instruments a version 0 bank keeps only drum sets for into drum sets that play the same.

    Instruments imported from DLS or SoundFont files carry no kind. Version 0 banks tell it by the program number.
    """
    for number, program in enumerate(bank.programs):
        if number in ibnk0.DRUM_SET_PROGRAMS and isinstance(program, ibnk.Instrument):
            bank.programs[number] = _as_drum_set(bank, program, system)


def _as_drum_set(bank: ibnk.Ibnk, instrument: ibnk.Instrument, system: wsys.Wsys) -> ibnk.DrumSet:
    """Return a drum set with a key per key of an instrument. Drum keys play at their wave's own pitch at any key.

    Drum keys of version 0 banks keep only random effects and a release of the envelope.
    """
    places = system.wave_ids()
    release = _direct_release(bank, instrument)
    rands: list[ibnk.Effect] = [each for each in instrument.effects if isinstance(each, ibnk.Rand)]
    del rands[ibnk0.SLOTS :]
    drum_set = ibnk.DrumSet()
    low = 0
    for key_region in instrument.key_regions:
        for key in range(low, min(key_region.key, ibnk0.DRUM_KEYS - 1) + 1):
            velocities = []
            for region in key_region.velocities:
                place = places.get(region.wave_id)
                base_key = system.groups[place[0]].waves[place[1]].base_key if place is not None else key
                pitch = region.pitch * SEMITONE ** (key - base_key)
                velocities.append(dataclasses.replace(region, pitch=pitch))

            while len(drum_set.keys) <= key:
                drum_set.keys.append(None)

            drum_set.keys[key] = ibnk.PercussionKey(
                instrument.volume, instrument.pitch, release=release, effects=list(rands), velocities=velocities
            )

        low = key_region.key + 1

    return drum_set


def _direct_release(bank: ibnk.Ibnk, instrument: ibnk.Instrument) -> int:
    """Return a drum key's direct release as near the instrument's volume release as it goes."""
    volume = next((each for each in instrument.oscillators if each.target == oscillators.TARGET_VOLUME), None)
    if volume is None:
        return 0

    def table(offset: int) -> oscillators.Table:
        return tuple((point.mode, point.time, point.value) for point in bank.envelope(offset))

    continues = volume.attack_envelope == volume.release_envelope
    attack, release = table(volume.attack_envelope), table(volume.release_envelope)
    reading = oscillators.Oscillator(volume.target, volume.rate, attack, release, release_continues=continues)
    seconds = oscillators.release_seconds(reading)
    longest = oscillators.DIRECT_RELEASE_TICKS
    ticks = round(seconds * oscillators.TICKS_PER_SECOND) if math.isfinite(seconds) else longest
    curve = SAMPLE_CELL << oscillators.DIRECT_RELEASE_CURVE_SHIFT
    return curve | max(1, min(longest, ticks))


def _velocity_regions(bank: ibnk.Ibnk) -> list[ibnk.VelocityRegion]:
    regions = []
    for program in bank.programs:
        if isinstance(program, ibnk.Instrument):
            for key_region in program.key_regions:
                regions += key_region.velocities
        elif isinstance(program, ibnk.DrumSet):
            for key in program.keys:
                regions += [] if key is None else key.velocities

    return regions


def _first_wave_archive(archive: "SoundArchive", bank: Bank) -> WaveArchive:
    if bank.wave_archives:
        return bank.wave_archives[0]

    name = FIRST_GROUP.format(bank.name or NEW_BANK_NAME)
    path = f"{WAVE_FOLDER}/{name}"
    taken = {each.external_path for each in archive.wave_archives}
    if path in taken:
        raise EditError(f"cannot create wave archive {name!r}: path {path!r} is already used")

    made = WaveArchive(
        name=PurePosixPath(name).stem, external_path=path, declared=declared(FileKind.WAVE_ARCHIVE, archive.platform)
    )
    archive.add(made)
    archive.set(bank, wave_archives=[made])
    return made


def _store_system(archive: "SoundArchive", bank: Bank, data: bytes) -> None:
    file = bank.wave_system
    if file is not None and contains(archive.files, file):
        archive.replace_file_data(file, data)
        return

    made = SoundFile(data)
    archive.add(made)
    archive.set(bank, wave_system=made)
