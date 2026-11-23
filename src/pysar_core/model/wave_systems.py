"""Resolve JAudio banks and samples through their wave system files.

bank_systems() finds the systems used by a bank. stored_waves() slices AW sample bytes using WSYS metadata.
JAudio1 bank regions can select several systems by ID. JAudio2 banks use the system assigned by their BAA command.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING
from weakref import WeakKeyDictionary

from pysar_core.codec import afc
from pysar_core.codec.audio import Audio
from pysar_core.errors import FormatError, NotFoundError, PysarCoreError, RenderError
from pysar_core.formats import FileKind
from pysar_core.formats.jaudio import aw, ibnk, wsys
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.files import Serialized, SoundFile, WaveArchive
from pysar_core.model.items import Bank, describe
from pysar_core.platform import Family
from pysar_core.sounds.jaudio1_banks import SystemGroup, WaveSystemsData
from pysar_core.sounds.jaudio2_banks import WaveSystemData, WaveSystemWaves

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


@dataclass(frozen=True, slots=True)
class WaveGroup:
    """A bank's slot and the wave records of its .aw file.

    index is the slot in bank.wave_archives. JAudio1 may use a different group index inside the source WSYS.
    """

    bank: Bank
    index: int
    records: Sequence[wsys.Wave]


_groups: "WeakKeyDictionary[SoundArchive, tuple[int, dict[int, WaveGroup]]]" = WeakKeyDictionary()


def numbered_banks(archive: "SoundArchive") -> dict[int, Bank]:
    """Index playable banks by their IBNK IDs rather than their list positions.

    Duplicate IDs select the first bank in JAudio1 and the last in JAudio2.
    """
    if not capabilities_of(archive).archive_banks:
        return {}

    first_plays = archive.family is Family.JAUDIO1
    found: dict[int, Bank] = {}
    for bank in archive.banks:
        file = bank.file
        if file is None or file.is_empty:
            continue

        try:
            number = ibnk.bank_number(Serialized().data(file))
        except PysarCoreError:
            continue

        if not (first_plays and number in found):
            found[number] = bank

    return found


def wave_system_data(archive: "SoundArchive", bank: Bank, system: wsys.Wsys) -> WaveSystemData:
    """Capture a JAudio2 wave system and its available sample data for later decoding.

    Missing .aw data becomes None in the corresponding group. Decoding does not read the archive again.
    """
    groups = [_aw_data(archive, wave_archive) for wave_archive in bank.wave_archives]
    return WaveSystemData(system, groups, [wave_archive.external_path for wave_archive in bank.wave_archives])


def bank_wave(bank: Bank, waves: WaveSystemWaves, wave: int) -> tuple[WaveArchive, int]:
    """Locate a bank's wave by its WSYS ID.

    Returns:
        The .aw file and the wave's zero-based index within that file.

    Raises:
        RenderError: If the wave ID has no matching archive slot.
    """
    place = waves.location(wave)
    if place is None or place[0] >= len(bank.wave_archives):
        raise RenderError(f"no wave ID {wave!r} in {describe(bank)}")

    group, index = place
    return bank.wave_archives[group], index


def group_of(archive: "SoundArchive", wave_archive: WaveArchive) -> WaveGroup | None:
    """Use the first bank whose readable wave system names this file. Return None if none does."""
    return _groups_of(archive).get(id(wave_archive))


def naming_groups(archive: "SoundArchive", wave_archive: WaveArchive) -> list[tuple[SoundFile, int]]:
    """Find the WSYS groups affected by editing an .aw file.

    JAudio1 matches group names across all wave systems. JAudio2 follows each bank's wave-system reference and slot.
    Unreadable systems are skipped for JAudio1.

    Returns:
        Distinct pairs of the WSYS file and its group index.
    """
    found: list[tuple[SoundFile, int]] = []
    if capabilities_of(archive).wave_system_ids:
        name = _aw_name(wave_archive)
        for file in archive.files:
            system = _system_of(file) if file.kind is FileKind.WAVE_SYSTEM else None
            for index, group in enumerate([] if system is None else system.groups):
                if group.name.casefold() == name:
                    found.append((file, index))

        return found

    for bank in archive.banks:
        system_file = bank.wave_system
        for index, each in enumerate(bank.wave_archives):
            named = any(file is system_file and at == index for file, at in found)
            if each is wave_archive and system_file is not None and not named:
                found.append((system_file, index))

    return found


def records_of(archive: "SoundArchive", wave_archive: WaveArchive) -> Sequence[wsys.Wave]:
    """Return records in file order. Files with no matching wave system return an empty sequence."""
    found = group_of(archive, wave_archive)
    return found.records if found is not None else ()


def stored_waves(archive: "SoundArchive", wave_archive: WaveArchive) -> list[memoryview]:
    """Borrow each wave's sample bytes from the .aw file.

    Raises:
        RenderError: If sample data is unavailable or a wave's byte range is out of bounds.
    """
    data = _data(wave_archive)
    waves = []
    for index, record in enumerate(records_of(archive, wave_archive)):
        try:
            waves.append(aw.wave_data(data, record))
        except FormatError as err:
            raise RenderError(f"cannot read wave {index!r} from {describe(wave_archive)}") from err

    return waves


def wave_audio(archive: "SoundArchive", wave_archive: WaveArchive, index: int) -> Audio:
    """Decode a wave and preserve its loop points.

    Raises:
        NotFoundError: If index is outside the available wave records.
        RenderError: If the wave data is unavailable or cannot be decoded.
    """
    records = records_of(archive, wave_archive)
    if not 0 <= index < len(records):
        raise NotFoundError(f"wave index {index!r} out of range for {describe(wave_archive)} ({len(records)} waves)")

    record = records[index]
    try:
        return afc.decode_wave(record, aw.wave_data(_data(wave_archive), record))
    except (FormatError, ValueError) as err:
        raise RenderError(f"cannot decode wave {index!r} from {describe(wave_archive)}") from err


def _data(wave_archive: WaveArchive) -> bytes | memoryview:
    if wave_archive.is_empty and wave_archive.external_path is not None:
        stored = wave_archive.external_path
        raise RenderError(f"wave data for {describe(wave_archive)} is unavailable at {stored!r}")

    return Serialized().data(wave_archive)


def _groups_of(archive: "SoundArchive") -> dict[int, WaveGroup]:
    revision = archive.history.revision
    cached = _groups.get(archive)
    if cached is not None and cached[0] == revision and not archive.history.editing:
        return cached[1]

    found: dict[int, WaveGroup] = {}
    named = _named_groups(archive) if capabilities_of(archive).wave_system_ids else None
    for bank in archive.banks:
        groups: Sequence[wsys.WaveGroup | None]
        if named is not None:
            groups = []
            for wave_archive in bank.wave_archives:
                match = named.get(_aw_name(wave_archive))
                if match is None:
                    groups.append(None)
                else:
                    _, named_system, index = match
                    groups.append(named_system.groups[index])
        else:
            system = _system_of(bank.wave_system)
            groups = [] if system is None else list(system.groups)

        pairs = zip(bank.wave_archives, groups, strict=False)
        for index, (wave_archive, group) in enumerate(pairs):
            if group is not None:
                found.setdefault(id(wave_archive), WaveGroup(bank, index, group.waves))

    if not archive.history.editing:
        _groups[archive] = (revision, found)

    return found


def _system_of(file: SoundFile | None) -> wsys.Wsys | None:
    if file is None or file.is_empty:
        return None

    try:
        contents = file.peek_contents()
    except PysarCoreError:
        return None

    return contents if isinstance(contents, wsys.Wsys) else None


# The first WSYS group wins when several groups name the same .aw file.
_Named = dict[str, tuple[SoundFile, wsys.Wsys, int]]
_named: "WeakKeyDictionary[SoundArchive, tuple[int, _Named]]" = WeakKeyDictionary()


def bank_systems(archive: "SoundArchive", bank: Bank) -> list[SoundFile]:
    """Return distinct JAudio1 wave systems in the order of the bank's wave archives."""
    found: list[SoundFile] = []
    for file, _ in _bank_groups(archive, bank):
        if not any(each is file for each in found):
            found.append(file)

    return found


def wave_systems_data(archive: "SoundArchive", bank: Bank) -> WaveSystemsData:
    """Capture JAudio1 groups and sample data in bank-slot order.

    Unmatched wave archives become None. Matched groups with unavailable sample
    data remain present but cannot play.
    """
    groups: list[SystemGroup | None] = []
    named = _named_groups(archive)
    for wave_archive in bank.wave_archives:
        found = named.get(_aw_name(wave_archive))
        if found is None:
            groups.append(None)
            continue

        _, system, index = found
        groups.append(SystemGroup(system, index, _aw_data(archive, wave_archive), wave_archive.external_path))

    return WaveSystemsData(groups)


def _bank_groups(archive: "SoundArchive", bank: Bank) -> list[tuple[SoundFile, wsys.WaveGroup]]:
    named = _named_groups(archive)
    found = []
    for wave_archive in bank.wave_archives:
        group = named.get(_aw_name(wave_archive))
        if group is not None:
            file, system, index = group
            found.append((file, system.groups[index]))

    return found


def _named_groups(archive: "SoundArchive") -> _Named:
    revision = archive.history.revision
    cached = _named.get(archive)
    if cached is not None and cached[0] == revision and not archive.history.editing:
        return cached[1]

    found: _Named = {}
    for file in archive.files:
        if file.kind is not FileKind.WAVE_SYSTEM:
            continue

        system = _system_of(file)
        for index, group in enumerate([] if system is None else system.groups):
            assert system is not None
            found.setdefault(group.name.casefold(), (file, system, index))

    if not archive.history.editing:
        _named[archive] = (revision, found)

    return found


def _aw_data(archive: "SoundArchive", wave_archive: WaveArchive) -> bytes | memoryview | None:
    """Get an .aw file's samples. None while it's missing.

    Opening holds every .aw file it finds. One missing then is read from where the archive looks now, so a file picked
    or a folder added since plays without reopening.
    """
    if not wave_archive.is_empty:
        return Serialized().data(wave_archive)

    stored = wave_archive.external_path
    if stored is None or archive.external_files.find(stored) is None:
        return None

    # Imported here because model.sources imports this module
    from pysar_core.model.sources.files import _external_data

    return _external_data(archive, wave_archive, stored, wave_archive)


def _aw_name(wave_archive: WaveArchive) -> str:
    stored = wave_archive.external_path or ""
    return PurePosixPath(stored).name.casefold()
