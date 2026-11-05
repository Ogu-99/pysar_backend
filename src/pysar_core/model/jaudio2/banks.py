"""Replace JAudio2 banks together with their wave data.

Bank replacement preserves the bank number and existing wave-system slots. The archive history records the bank and
companion changes as one edit.
"""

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
from pysar_core.sounds.jaudio2_writing import split_waves

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

FIRST_GROUP = "{}" + GROUP_NUMBER + "0.aw"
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
