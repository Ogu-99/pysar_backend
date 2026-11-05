"""Replace NintendoWare banks with their companion wave archives.

Replacement reuses a wave archive only when no other resource depends on it. New wave archives join the bank's groups
and all wave IDs are changed to name the chosen destination.
"""

from typing import TYPE_CHECKING

from pysar_core.formats.nw.common import ItemType, make_item_id
from pysar_core.model import wave_archive_lists
from pysar_core.model.files import SoundFile, WaveArchive
from pysar_core.model.items import Bank, Group
from pysar_core.model.wave_archive_numbers import wave_archives_named_by
from pysar_core.sounds.nw import wave_ids_in

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


def replace_with_waves(archive: "SoundArchive", file: SoundFile, data: bytes, waves: bytes) -> None:
    """Replace a file and its wave data together as one undoable history edit."""
    named = wave_archives_named_by(file)
    old_waves = _own_wave_archive(archive, file)
    with archive.history.edit("Replace a file and its waves"):
        archive.replace_file_data(file, data)
        if old_waves is not None:
            new_waves = old_waves
            archive.replace_file_data(new_waves, waves)
        else:
            new_waves = WaveArchive(waves)
            archive.add(new_waves)
            for group in archive.groups_of(file):
                archive.add_to_group(group, new_waves)

        number = archive.wave_archives.index(new_waves)
        item_id = make_item_id(ItemType.WAVE_ARCHIVE, number)
        for wave_id in wave_ids_in(file.contents):
            archive.history.set(wave_id, "wave_archive_id", item_id)

        wave_archive_lists.follow(archive, file, named)


def _own_wave_archive(archive: "SoundArchive", file: SoundFile) -> WaveArchive | None:
    named = list(wave_archives_named_by(file))
    if len(named) != 1 or named[0] >= len(archive.wave_archives):
        return None

    wave_archive = archive.wave_archives[named[0]]
    for user in archive.users(wave_archive):
        mine = user is file or (isinstance(user, Bank) and user.file is file)
        if not mine and not isinstance(user, Group):
            return None

    return wave_archive
