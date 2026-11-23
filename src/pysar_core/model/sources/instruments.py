"""Resolve playable instruments and wave locations from archive items.

instruments_of() caches bank adapters while their raw source files remain unchanged. Wii waves live beside each bank or
wave-sound file. Newer NintendoWare files reference archive-wide wave IDs. Nitro banks use wave-archive slots.

JAudio banks resolve wave IDs through WSYS files. Their instruments are retained for every bank because sequences may
switch banks during playback. Wave audio remains lazy and bounded by the sound adapter's decoded-audio budget.

wave_sound_file_data() caches a file's entries the same way. A file holds
hundreds of wave sounds, and each of them asks for the whole file.
"""

from functools import partial
from typing import TYPE_CHECKING, Any
from weakref import WeakKeyDictionary, ref

from pysar_core.errors import RenderError
from pysar_core.formats import FileKind
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.files import Serialized, SoundFile, StoredFile, WaveArchive
from pysar_core.model.items import Bank, SequenceSound, Sound, WaveSound, describe
from pysar_core.model.wave_archive_numbers import bank_slots, wave_archives_named_by
from pysar_core.model.wave_systems import bank_systems, bank_wave, wave_system_data, wave_systems_data
from pysar_core.model.wave_systems import numbered_banks as numbered_banks
from pysar_core.rendering import Instruments
from pysar_core.rendering.instruments import NumberedBanks
from pysar_core.sounds import Waves, WaveSoundData
from pysar_core.sounds.jaudio2_banks import WaveSystemWaves
from pysar_core.sounds.nitro import BankWaves
from pysar_core.sounds.nw import WaveArchiveData, WaveIdWaves

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

from ._cache import _put, _take
from .files import _contents, _detected, _parsed, _stored_data

_ReadFrom = tuple[object, ...]
_CachedBank = tuple[_ReadFrom, Instruments]
_instruments: "WeakKeyDictionary[SoundArchive, dict[int, _CachedBank]]" = WeakKeyDictionary()
# A game's sound effects go back and forth between dozens of banks. With only
# a few kept, timing them reads a bank again for every few sounds. Keeping 32
# takes under 10 MB for New Super Mario Bros. Wii and Super Mario 3D World.
CACHED_BANKS = 32
_CachedWaveSounds = tuple[_ReadFrom, WaveSoundData]
_wave_sounds: "WeakKeyDictionary[SoundArchive, dict[int, _CachedWaveSounds]]" = WeakKeyDictionary()
CACHED_WAVE_SOUND_FILES = 4


def instruments_of(archive: "SoundArchive", bank: Bank) -> Instruments:
    """Return a bank adapter with lazy wave decoding. Raw source snapshots may share the adapter."""
    read_from = _read_from(archive, bank)
    cached = _instruments.setdefault(archive, {})
    found = _take(cached, id(bank))
    if found is not None and read_from is not None and found[0] == read_from:
        return found[1]

    contents, formats = _contents(archive, bank.file, {FileKind.BANK}, bank)
    waves = formats.waves_of(contents, _stored_waves(archive, bank.file, bank))
    instruments = Instruments(formats.bank_of(contents, waves))
    if read_from is not None:
        _put(cached, id(bank), (read_from, instruments), _kept_banks(archive))

    return instruments


def _kept_banks(archive: "SoundArchive") -> int:
    if capabilities_of(archive).archive_banks:
        return max(CACHED_BANKS, len(archive.banks))

    return CACHED_BANKS


def _read_from(archive: "SoundArchive", bank: Bank) -> _ReadFrom | None:
    file = bank.file
    if file is None:
        return None

    stored: list[StoredFile | None] = [file, file.wave_archive]
    capabilities = capabilities_of(archive)
    if capabilities.wave_system_ids:
        stored += [*bank_systems(archive, bank), *bank.wave_archives]
    elif capabilities.wave_systems:
        stored += [bank.wave_system, *bank.wave_archives]
    elif capabilities.bank_wave_archive_slots:
        stored += bank.wave_archives
    elif capabilities.wave_archive_items:
        stored += _named_wave_archives(archive, file, FileKind.BANK, bank)

    slots = tuple(bank_slots(bank)) if capabilities.bank_wave_archive_slots else ()
    return _state_read(archive, stored, slots)


def _wave_sounds_read_from(archive: "SoundArchive", file: SoundFile) -> _ReadFrom | None:
    stored: list[StoredFile | None] = [file, file.wave_archive]
    if capabilities_of(archive).wave_archive_items:
        stored += _named_wave_archives(archive, file, FileKind.WAVE_SOUND, file)

    return _state_read(archive, stored)


def _named_wave_archives(
    archive: "SoundArchive", file: SoundFile, kind: FileKind, item: object
) -> list[StoredFile | None]:
    """Return the wave archives a file names by number, None for a number the archive doesn't have."""

    def read() -> object:
        # The adapter is read from the same parse right after. Parsing a
        # bank twice takes longer than anything else about its first note.
        return _contents(archive, file, {kind}, item)[0]

    count = len(archive.wave_archives)
    named = sorted(wave_archives_named_by(file, read))
    return [archive.wave_archives[i] if i < count else None for i in named]


def _state_read(
    archive: "SoundArchive", stored: list[StoredFile | None], slots: tuple[int, ...] = ()
) -> _ReadFrom | None:
    """Describe the raw files an adapter is read from.

    The result also says where the archive looks for external files.

    Returns:
        None while one of the files is parsed. Its contents can then change in
        place, and an adapter read from them must not be kept.
    """
    if any(each is not None and each.is_loaded for each in stored):
        return None

    snapshots = [None if each is None else (each, each.snapshot()) for each in stored]
    return (archive.path, _lookup_of(archive), slots, *snapshots)


def _lookup_of(archive: "SoundArchive") -> tuple[object, ...]:
    """Where external files are looked up. A file picked or a folder added since may find a missing companion."""
    picked = tuple(sorted((path, str(file)) for path, file in archive.picked_files.items()))
    return tuple(archive.search_folders), picked, tuple(archive.external_folders)


def bank_of(sound: SequenceSound) -> Bank:
    """Return the sequence sound's first bank or raise RenderError when it has none."""
    bank = sound.banks[0] if sound.banks else None
    if bank is None:
        raise RenderError(f"cannot play {describe(sound)} without a bank")

    return bank


def numbered_instruments(archive: "SoundArchive") -> NumberedBanks:
    """Create lazy bank lookups using the numbers stored in JAudio bank files."""
    banks = numbered_banks(archive)
    owner = ref(archive)

    def read(number: int) -> Instruments:
        model = owner()
        if model is None:
            raise RenderError("cannot load banks after their archive has been released")
        return instruments_of(model, banks[number])

    return NumberedBanks(banks, read)


def wave_sound_data_of(archive: "SoundArchive", sound: WaveSound) -> WaveSoundData:
    """Read wave-sound entries and verify that the sound's selected entry exists."""
    data = wave_sound_file_data(archive, sound.file, sound)
    if not 0 <= sound.index < len(data.entries):
        raise RenderError(f"cannot play {describe(sound)}: wave-sound entry {sound.index!r} is missing")

    return data


def wave_sound_file_data(archive: "SoundArchive", file: SoundFile | None, item: object) -> WaveSoundData:
    """Read all entries of a wave-sound file with lazy access to their waves.

    The result is shared while the file and its wave archives stay unchanged.
    Callers must leave it as it is.

    Args:
        item: The referring item to identify in errors. A shared result names
            the item it was first read for when a wave archive turns out to
            be missing.
    """
    read_from = None if file is None else _wave_sounds_read_from(archive, file)
    cached = _wave_sounds.setdefault(archive, {})
    found = _take(cached, id(file))
    if found is not None and read_from is not None and found[0] == read_from:
        return found[1]

    contents, formats = _contents(archive, file, {FileKind.WAVE_SOUND}, item)
    waves = formats.waves_of(contents, _stored_waves(archive, file, item))
    data = formats.wave_sound_data_of(contents, waves)
    if read_from is not None:
        _put(cached, id(file), (read_from, data), CACHED_WAVE_SOUND_FILES)

    return data


def wave_of(archive: "SoundArchive", sound: WaveSound) -> tuple[WaveArchive, int]:
    """Locate the wave played by the first note of a wave-sound entry.

    Returns:
        Owning wave archive and the wave's index within it.
    """
    data = wave_sound_data_of(archive, sound)
    wave = data.entries[sound.index].wave
    if wave is None:
        raise RenderError(f"cannot find a wave for {describe(sound)}")

    return stored_wave(archive, data.waves, wave, sound)


def instrument_wave_of(archive: "SoundArchive", bank: Bank, wave: int) -> tuple[WaveArchive, int]:
    """Locate a bank wave by its adapter index.

    Returns:
        Owning wave archive and the wave's index within it.
    """
    waves = instruments_of(archive, bank).bank.waves
    return stored_wave(archive, waves, wave, bank)


def copy_instruments_of(archive: "SoundArchive", bank: Bank, copy: SoundFile) -> Instruments:
    """Read a group's bank-file override without caching it.

    GroupItem overrides may have wave data independent of the archive's primary bank file.
    """
    contents, formats = _contents(archive, copy, {FileKind.BANK}, bank)
    waves = formats.waves_of(contents, _stored_waves(archive, copy, bank))
    return Instruments(formats.bank_of(contents, waves))


def _stored_waves(archive: "SoundArchive", file: SoundFile | None, item: object) -> Any:
    capabilities = capabilities_of(archive)
    if capabilities.wave_system_ids and isinstance(item, Bank):
        return wave_systems_data(archive, item)

    if capabilities.wave_systems and isinstance(item, Bank):
        system, _ = _contents(archive, item.wave_system, {FileKind.WAVE_SYSTEM}, item)
        return wave_system_data(archive, item, system)

    if capabilities.bank_wave_archive_slots and isinstance(item, Bank):
        return partial(_bank_wave_archive_data, ref(archive), item)

    if capabilities.wave_archive_items:
        wave_archives: WaveArchiveData = partial(_wave_archive_data, ref(archive), item)
        return wave_archives

    if file is None or file.wave_archive is None:
        raise RenderError(f"cannot play {describe(item)} without a wave archive")

    return _wave_archive_contents(file.wave_archive)


def _wave_archive_data(owner: "ref[SoundArchive]", item: object, index: int) -> Any:

    # A cached wave callback must not retain its weakly keyed archive.
    archive = owner()
    if archive is None:
        raise RenderError("cannot load waves after their archive has been released")
    wave_archive = _wave_archive(archive, index, item)
    if wave_archive.is_loaded:
        return wave_archive.peek_contents()

    data = _stored_data(archive, wave_archive, item)
    detected = wave_archive.detected if wave_archive.declared is not None else _detected(data)
    if detected is None or detected.kind is not FileKind.WAVE_ARCHIVE:
        return data

    # Parsed once per file state. Every renderer and timing of a sound reads the table, which takes ms for a
    # thousand waves.
    return _parsed(archive, wave_archive, detected, data)


def _bank_wave_archive_data(owner: "ref[SoundArchive]", bank: Bank, slot: int) -> Any:
    archive = owner()
    if archive is None:
        raise RenderError("cannot load waves after their archive has been released")
    slots = bank.wave_archive_slots or range(len(bank.wave_archives))
    if slot not in slots:
        return None

    wave_archive = bank.wave_archives[list(slots).index(slot)]
    if wave_archive.is_loaded:
        return wave_archive.peek_contents()

    return _stored_data(archive, wave_archive, bank)


def _wave_archive_contents(wave_archive: WaveArchive) -> Any:
    if wave_archive.is_loaded:
        return wave_archive.peek_contents()

    return Serialized().data(wave_archive)


def stored_wave(
    archive: "SoundArchive", waves: Waves, wave: int, item: Sound | Bank, file: SoundFile | None = None
) -> tuple[WaveArchive, int]:
    """Locate the stored samples for a wave exposed by a sound adapter.

    Args:
        file: Group-specific file override. None uses the item's primary file.

    Returns:
        Owning wave archive and the wave's index within it.

    Raises:
        RenderError: If samples are unavailable or the wave is generated by DS PSG hardware.
    """
    if not 0 <= wave < len(waves):
        raise RenderError(f"cannot find wave {wave!r} for {describe(item)}")

    if isinstance(waves, WaveIdWaves):
        archive_index, index = waves.location(wave)
        return _wave_archive(archive, archive_index, item), index

    if isinstance(waves, WaveSystemWaves) and isinstance(item, Bank):
        return bank_wave(item, waves, wave)

    if isinstance(waves, BankWaves) and isinstance(item, Bank):
        location = waves.location(wave)
        if location is None:
            raise RenderError(f"wave {wave!r} of {describe(item)} uses PSG hardware and has no stored samples")

        slot, index = location
        return _slot_wave_archive(item, slot), index

    file = item.file if file is None else file
    wave_archive = file.wave_archive if file is not None else None
    if wave_archive is None:
        raise RenderError(f"cannot find stored samples for {describe(item)}")

    return wave_archive, wave


def _slot_wave_archive(bank: Bank, slot: int) -> WaveArchive:
    pairs = zip(bank_slots(bank), bank.wave_archives, strict=False)
    for each, wave_archive in pairs:
        if each == slot:
            return wave_archive

    raise RenderError(f"cannot find wave-archive slot {slot!r} for {describe(bank)}")


def _wave_archive(archive: "SoundArchive", index: int, item: object) -> WaveArchive:
    if not 0 <= index < len(archive.wave_archives):
        raise RenderError(f"cannot play {describe(item)}: wave archive {index!r} is missing")

    return archive.wave_archives[index]
