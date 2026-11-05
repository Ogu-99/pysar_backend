"""Replace JAudio1 banks together with their external wave data.

replace_with_waves() assigns a free wave-system ID and creates a companion AW file. Bank references and archive
membership change in one history edit.
"""

from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from pysar_core.errors import EditError
from pysar_core.formats import FileKind
from pysar_core.formats.jaudio import ibnk, ibnk0, wsys
from pysar_core.model.files import Serialized, SoundFile, WaveArchive
from pysar_core.model.items import describe
from pysar_core.model.jaudio1.layout import WAVE_FOLDER
from pysar_core.model.jaudio1.loading import declared
from pysar_core.sounds.jaudio2_writing import split_waves

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

NEW_WAVES = "{}_{}.aw"
NEW_BANK_NAME = "BANK"
# 0xFFFF selects the bank's own wave system instead of a numbered system.
MAX_SYSTEM_ID = 0xFFFE


def replace_with_waves(archive: "SoundArchive", file: SoundFile, data: bytes, waves: bytes) -> None:
    """Replace a bank and its waves in one undoable edit.

    The bank keeps its numeric ID. New waves receive a separate wave system and an unused companion path.

    Args:
        waves: Packed wave-system and AW data returned by the JAudio sound adapter.
    """
    bank = next((each for each in archive.banks if each.file is file), None)
    if bank is None:
        raise EditError("cannot replace bank waves: the file does not belong to an archive bank")

    system_data, wave_data = split_waves(waves)
    system = wsys.read(system_data)
    if len(system.groups) != 1:
        raise EditError(f"expected one wave-system group for bank replacement, got {len(system.groups)!r}")

    new = ibnk0.read(data)
    if not file.is_empty:
        new.bank_id = ibnk.bank_number(Serialized().data(file))

    system.wsys_id = _free_system_id(archive)
    for region in _velocity_regions(new):
        region.wsys_id = system.wsys_id

    path = _new_path(archive, bank.name or NEW_BANK_NAME)
    system.groups[0].name = PurePosixPath(path).name
    system.scenes = system.scenes[:1]
    with archive.history.edit(f"Give {describe(bank)} new waves"):
        archive.replace_file_data(file, ibnk0.write(new))
        system_file = SoundFile(wsys.write(system), declared=declared(FileKind.WAVE_SYSTEM))
        archive.add(system_file)
        wave_archive = WaveArchive(
            wave_data, name=PurePosixPath(path).stem, external_path=path, declared=declared(FileKind.WAVE_ARCHIVE)
        )
        archive.add(wave_archive)
        archive.set(bank, wave_archives=[wave_archive], wave_system=system_file)


def _free_system_id(archive: "SoundArchive") -> int:
    ids = set()
    for file in archive.files:
        if file.kind is FileKind.WAVE_SYSTEM and not file.is_empty:
            contents = file.peek_contents()
            if isinstance(contents, wsys.Wsys):
                ids.add(contents.wsys_id)

    free = max(ids, default=-1) + 1
    if free > MAX_SYSTEM_ID:
        free = next((number for number in range(MAX_SYSTEM_ID + 1) if number not in ids), MAX_SYSTEM_ID + 1)
    if free > MAX_SYSTEM_ID:
        raise EditError(f"archive uses every wave-system ID in 0..{MAX_SYSTEM_ID!r}")

    return free


def _new_path(archive: "SoundArchive", name: str) -> str:
    folder = WAVE_FOLDER
    for wave_archive in archive.wave_archives:
        if wave_archive.external_path is not None:
            folder = PurePosixPath(wave_archive.external_path).parent.as_posix()
            break

    taken = {(each.external_path or "").casefold() for each in archive.wave_archives}
    number = 0
    while True:
        path = f"{folder}/{NEW_WAVES.format(name, number)}"
        if path.casefold() not in taken:
            return path

        number += 1


def _velocity_regions(bank: ibnk0.Ibnk0) -> list[ibnk.VelocityRegion]:
    regions = []
    for program in bank.programs:
        if isinstance(program, ibnk0.Instrument):
            for key_region in program.key_regions:
                regions += key_region.velocities
        elif isinstance(program, ibnk0.DrumSet):
            for key in program.keys:
                regions += [] if key is None else key.velocities

    return regions
