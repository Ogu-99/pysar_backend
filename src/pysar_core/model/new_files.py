"""Create empty archive files using the target format versions.

Wave-sound files receive any companion wave data required by the family. Standalone wave archives are available only
on platforms that store them as separate archive items.
"""

from pysar_core.model.archive import SoundArchive
from pysar_core.model.families import archive_format
from pysar_core.model.file_imports import add_wave_archive
from pysar_core.model.files import SoundFile, WaveArchive
from pysar_core.sounds import sound_formats


def new_wave_sound_data(archive: SoundArchive) -> SoundFile:
    """Add empty wave-sound data and its required companion waves in one history edit."""
    formats = sound_formats(archive.family, archive.platform)
    data, waves = formats.empty_wave_sound_data(archive.target)
    file = SoundFile(data)
    with archive.history.edit("Add wave sound data"):
        archive.add(file)
        if waves is not None:
            store = archive_format(archive.family, archive.platform).replace_with_waves
            store(archive, file, data, waves)

    return file


def new_wave_archive(archive: SoundArchive, name: str | None = None) -> WaveArchive:
    """Add an empty standalone wave archive. Wii waves must belong to a bank or wave-sound file."""
    formats = sound_formats(archive.family, archive.platform)
    data = formats.empty_wave_archive(archive.target)
    return add_wave_archive(archive, data, name=name)
