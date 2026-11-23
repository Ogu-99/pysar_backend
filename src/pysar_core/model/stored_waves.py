"""Inspect stored waves and find the sounds that use them.

Wave headers can be read without decoding audio. encoding_changes() compares one with the audio it was encoded from.
Stored views avoid copying large sample collections.
Usage queries include bank group copies and the first note played by each wave sound.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pysar_core.binary import Buffer
from pysar_core.codec.audio import Audio, AudioChanges, audio_changes
from pysar_core.errors import EditError, PysarCoreError, RenderError
from pysar_core.formats import FileKind
from pysar_core.formats.detection import detect
from pysar_core.formats.nitro import swav
from pysar_core.formats.support import format_of
from pysar_core.model import sources, wave_contents, wave_systems
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.files import RawWaveData, SoundFile, WaveArchive
from pysar_core.model.items import Bank, Group, WaveSound, describe
from pysar_core.platform import Family, Platform
from pysar_core.sounds import Waves, sound_formats
from pysar_core.sounds.banks import Bank as BankData

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


@dataclass(frozen=True, slots=True)
class WaveHeader:
    """Describe a wave without decoding its samples.

    Attributes:
        sample_format: Numeric encoding code used by the format family.
        sample_count: Number of sample frames.
        loop: Start-inclusive and end-exclusive frame indices. None means no loop.
    """

    sample_format: int
    channel_count: int
    sample_rate: int
    sample_count: int
    loop: tuple[int, int] | None


@dataclass(frozen=True, slots=True)
class StoredWaves:
    """Keep stored wave bytes and any metadata held outside those bytes.

    Attributes:
        waves: Bytes or borrowed views. Views retain their backing buffer and must not be mutated.
        whole: Whether each element is a complete wave file.
        headers: Metadata for raw waves without their own header. None means the waves contain headers.
    """

    wave_archive: WaveArchive
    waves: tuple[bytes | memoryview, ...]
    whole: bool
    headers: tuple[WaveHeader, ...] | None = None


@dataclass(frozen=True, slots=True)
class PlayingRegion:
    """Identify a bank program and key/velocity ranges that play a wave. A group identifies an alternate bank copy."""

    bank: Bank
    program: int
    keys: range
    velocities: range
    group: Group | None = None


@dataclass(frozen=True, slots=True)
class WavePlayers:
    """Collect bank regions and wave sounds using a wave. Sounds retain archive order."""

    regions: tuple[PlayingRegion, ...] = ()
    sounds: tuple[WaveSound, ...] = ()


_Found = dict[tuple[int, int], tuple[WaveArchive, list[PlayingRegion], list[WaveSound]]]


def stored_waves(archive: "SoundArchive", wave_archive: WaveArchive) -> StoredWaves:
    """Return stored wave bytes without copying complete archives.

    Older Wii raw waves are reconstructed as complete files.

    Raises:
        RenderError: If the sample data is in neither the archive, its group files nor its external file.
        EditError: If the resource is not a wave archive.
    """
    if capabilities_of(archive).wave_systems:
        return _system_waves(archive, wave_archive)

    if isinstance(wave_archive, RawWaveData):
        if wave_archive.is_empty:
            raise RenderError(f"cannot load {describe(wave_archive)} without sample data from a group file")

        made_up = tuple(wave_contents.waves(archive, wave_archive))
        return StoredWaves(wave_archive, made_up, True)

    formats = sound_formats(archive.family, archive.platform)
    if wave_archive.is_empty:
        contents = sources.stored_contents(archive, wave_archive, wave_archive)
    else:
        contents = wave_archive.peek_contents()

    files = formats.wave_archive_files(contents)
    if files is None:
        raise EditError(f"cannot read waves from {describe(wave_archive)} because it is not a wave archive")

    whole = archive.family is not Family.NITRO
    return StoredWaves(wave_archive, tuple(files), whole)


def _system_waves(archive: "SoundArchive", wave_archive: WaveArchive) -> StoredWaves:
    records = wave_systems.records_of(archive, wave_archive)
    formats = sound_formats(archive.family, archive.platform)
    headers = []
    for record in records:
        timing = formats.wave_timing(record)
        sample_format, channels = formats.wave_encoding(record)
        rate, count = timing.sample_rate, timing.sample_count
        headers.append(WaveHeader(sample_format, channels, rate, count, timing.loop))

    waves = tuple(wave_systems.stored_waves(archive, wave_archive)) if records else ()
    return StoredWaves(wave_archive, waves, False, tuple(headers))


def wave_audio(archive: "SoundArchive", wave_archive: WaveArchive, index: int) -> Audio:
    """Decode one stored wave with its loop. Missing indices raise NotFoundError."""
    if capabilities_of(archive).wave_systems:
        return wave_systems.wave_audio(archive, wave_archive, index)

    data = wave_contents.wave(archive, wave_archive, index)
    detected = detect(data)
    contents = format_of(detected.family, detected.platform, FileKind.WAVE).read(data)
    return sound_formats(detected.family, detected.platform).wave_audio(contents)


def wave_header(family: Family, platform: Platform, wave: Buffer, *, whole: bool = True) -> WaveHeader:
    """Read encoding and timing metadata without decoding samples.

    Args:
        whole: False accepts headerless DS wave-archive entries. Other families require complete wave files.
    """
    if family is Family.NITRO and not whole:
        contents = swav.Swav(swav.read_wave_data(wave))
    else:
        contents = format_of(family, platform, FileKind.WAVE).read(wave)

    formats = sound_formats(family, platform)
    timing = formats.wave_timing(contents)
    sample_format, channels = formats.wave_encoding(contents)
    rate, count = timing.sample_rate, timing.sample_count
    return WaveHeader(sample_format, channels, rate, count, timing.loop)


def encoding_changes(family: Family, platform: Platform, audio: Audio, wave: Buffer) -> AudioChanges:
    """Tell what encoding audio as this wave file changed to fit the platform."""
    header = wave_header(family, platform, wave)
    return audio_changes(audio, header.channel_count, header.sample_rate)


def wave_players(archive: "SoundArchive") -> dict[tuple[WaveArchive, int], WavePlayers]:
    """Map wave-archive identities and indices to their users.

    Unreferenced waves are omitted. Unreadable banks and wave sounds contribute no users.
    """
    found: _Found = {}
    for bank in archive.banks:
        try:
            instruments = sources.instruments_of(archive, bank).bank
        except PysarCoreError:
            continue

        _add_regions(archive, found, instruments, bank)

    for group, bank, copy in _bank_copies(archive):
        try:
            instruments = sources.copy_instruments_of(archive, bank, copy).bank
        except PysarCoreError:
            continue

        _add_regions(archive, found, instruments, bank, group, copy)

    _add_sounds(archive, found)
    return {
        (wave_archive, index): WavePlayers(tuple(regions), tuple(sounds))
        for (_, index), (wave_archive, regions, sounds) in found.items()
    }


def _add_regions(
    archive: "SoundArchive",
    found: _Found,
    instruments: BankData,
    bank: Bank,
    group: Group | None = None,
    copy: SoundFile | None = None,
) -> None:
    located: dict[int, tuple[WaveArchive, int] | None] = {}
    waves = instruments.waves
    for program, played in enumerate(instruments.programs):
        for key_region in played or ():
            for region in key_region.velocities:
                number = region.instrument.wave
                if number not in located:
                    located[number] = _located(archive, waves, number, bank, copy)

                place = located[number]
                if place is not None:
                    velocities = region.velocities
                    playing = PlayingRegion(bank, program, key_region.keys, velocities, group)
                    _players(found, *place)[0].append(playing)


def _add_sounds(archive: "SoundArchive", found: _Found) -> None:
    read: dict[int, Waves | None] = {}
    entries: dict[int, list[int | None]] = {}
    for sound in archive.sounds:
        if not isinstance(sound, WaveSound) or sound.file is None:
            continue

        key = id(sound.file)
        if key not in read:
            try:
                data = sources.wave_sound_file_data(archive, sound.file, sound)
            except PysarCoreError:
                read[key] = None
                continue

            read[key] = data.waves
            entries[key] = [entry.wave for entry in data.entries]

        waves, waves_of_entries = read[key], entries.get(key, [])
        if waves is None or not 0 <= sound.index < len(waves_of_entries):
            continue

        number = waves_of_entries[sound.index]
        place = None if number is None else _located(archive, waves, number, sound)
        if place is not None:
            _players(found, *place)[1].append(sound)


def _located(
    archive: "SoundArchive", waves: Waves, number: int, item: Bank | WaveSound, copy: SoundFile | None = None
) -> tuple[WaveArchive, int] | None:
    try:
        return sources.stored_wave(archive, waves, number, item, copy)
    except PysarCoreError:
        return None


def _players(found: _Found, wave_archive: WaveArchive, index: int) -> tuple[list[PlayingRegion], list[WaveSound]]:
    key = (id(wave_archive), index)
    if key not in found:
        found[key] = (wave_archive, [], [])

    _, regions, sounds = found[key]
    return regions, sounds


def _bank_copies(archive: "SoundArchive") -> Iterator[tuple[Group, Bank, SoundFile]]:
    if not capabilities_of(archive).stores(Group, "items"):
        return

    banks: dict[int, list[Bank]] = {}
    for bank in archive.banks:
        if bank.file is not None:
            banks.setdefault(id(bank.file), []).append(bank)

    for group in archive.groups:
        for entry in group.items:
            copy = entry.copy
            if isinstance(copy, SoundFile):
                for bank in banks.get(id(entry.file), []):
                    yield group, bank, copy
