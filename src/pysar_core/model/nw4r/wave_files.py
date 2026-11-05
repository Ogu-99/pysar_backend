"""Keep Wii bank and wave-sound files paired with their samples.

Early formats describe raw sample data inside the owning file. Later formats reference a separate wave archive.
Replacement reuses an exclusively owned archive when its storage type remains compatible.
"""

from typing import TYPE_CHECKING

from pysar_core.binary import Buffer
from pysar_core.errors import FormatError
from pysar_core.formats import FileKind
from pysar_core.formats.detection import detect
from pysar_core.formats.nw4r import rbnk, rwsd
from pysar_core.model.files import RawWaveData, SoundFile, WaveArchive

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

WAVE_ARCHIVE_FEATURES = {FileKind.BANK: rbnk.WAVE_ARCHIVES, FileKind.WAVE_SOUND: rwsd.WAVE_ARCHIVES}


def _has_own_waves(data: Buffer) -> bool:
    try:
        detected = detect(data)
    except FormatError:
        return False

    feature = WAVE_ARCHIVE_FEATURES.get(detected.kind)
    return feature is not None and not feature.available_in(detected.version)


def waves_for(file_data: Buffer, waves: bytes | memoryview) -> WaveArchive:
    """Choose raw samples or a wave archive from the owning file version."""
    if _has_own_waves(file_data):
        return RawWaveData(waves)

    return WaveArchive(waves)


def replace_with_waves(archive: "SoundArchive", file: SoundFile, data: bytes, waves: bytes) -> None:
    """Replace a file and its sample data in one undoable edit.

    An exclusively used wave archive is reused when its storage type matches. Otherwise the file receives a new one.
    """
    new_waves = waves_for(data, waves)
    with archive.history.edit("Replace a file and its waves"):
        archive.replace_file_data(file, data)

        old_waves = file.wave_archive
        is_raw = isinstance(new_waves, RawWaveData)
        same_kind = isinstance(old_waves, RawWaveData) == is_raw
        if old_waves is not None and same_kind and archive.users(old_waves) == [file]:
            archive.replace_file_data(old_waves, waves)
        else:
            archive.add(new_waves)
            archive.set(file, wave_archive=new_waves)
