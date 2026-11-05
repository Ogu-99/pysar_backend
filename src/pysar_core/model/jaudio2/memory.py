"""Compare JAudio2 edits with the loaded memory requirements.

These diagnostics use the original file sizes and game profile limits. They also identify wave groups that need scene-
specific loading.
"""

from typing import TYPE_CHECKING

from pysar_core.errors import PysarCoreError
from pysar_core.model.files import Serialized, SoundFile, StoredFile, WaveArchive
from pysar_core.model.items import Bank, SequenceSound, Sound
from pysar_core.model.jaudio2.layout import layout_of
from pysar_core.model.nitro.memory import GrownFile, MemoryGrowth

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


def memory_growth(archive: "SoundArchive") -> MemoryGrowth:
    from pysar_core.formats.jaudio import baa
    from pysar_core.model.jaudio2.saving import saved

    layout = layout_of(archive)
    if layout is None or layout.loaded_baa is None:
        return MemoryGrowth()

    size = len(baa.write(saved(archive).baa))
    tables = None if size <= layout.loaded_baa else (layout.loaded_baa, size)
    serialized = Serialized()
    files: list[GrownFile] = []
    present: list[StoredFile] = [*archive.wave_archives, *archive.files]
    for file in present:
        loaded = layout.loaded_sizes.get(file)
        if loaded is None or file.is_empty:
            continue

        now = serialized.size(file)
        if now > loaded:
            items, sounds = _users(archive, file)
            files.append(GrownFile(file, items, sounds, loaded, now))

    return MemoryGrowth(tuple(files), (), tables)


def oversized_sequences(archive: "SoundArchive") -> list[tuple[SoundFile, int, int]]:
    layout = layout_of(archive)
    block = None if layout is None else layout.game.sequence_block
    if layout is None or block is None:
        return []

    serialized = Serialized()
    found = []
    for file in archive.files:
        if file in layout.sequence_ids or _plays_music(archive, file):
            size = 0 if file.is_empty else serialized.size(file)
            if size > block:
                found.append((file, size, block))

    return found


def scene_bound_banks(archive: "SoundArchive") -> list[tuple[Bank, WaveArchive]]:
    from pysar_core.formats.jaudio import wsys
    from pysar_core.model.jaudio2.loading import filled_groups

    layout = layout_of(archive)
    if layout is None:
        return []

    masks = {
        id(file): command.values[1]
        for command, file in layout.all_commands()
        if command.tag == b"ws  " and file is not None
    }
    found = []
    for bank in archive.banks:
        file = bank.wave_system
        if file is None or id(file) not in masks:
            continue

        try:
            contents = file.peek_contents()
        except PysarCoreError:
            continue

        if not isinstance(contents, wsys.Wsys) or len(contents.groups) < 2:
            continue

        filled = filled_groups(contents.groups)
        if len(filled) != 1 or filled == layout.filled_groups.get(file):
            continue

        (group,) = filled
        if masks[id(file)] >> group & 1 or group >= len(bank.wave_archives):
            continue

        found.append((bank, bank.wave_archives[group]))

    return found


def _plays_music(archive: "SoundArchive", file: SoundFile) -> bool:
    from pysar_core.model.jaudio2.sequence_archive import is_member

    layout = layout_of(archive)
    return layout is not None and is_member(layout, file)


def _users(archive: "SoundArchive", file: StoredFile) -> tuple[tuple[object, ...], tuple[Sound, ...]]:
    if isinstance(file, WaveArchive):
        banks = tuple(bank for bank in archive.banks if any(each is file for each in bank.wave_archives))
        return banks or (file,), ()

    sounds = tuple(sound for sound in archive.sounds if isinstance(sound, SequenceSound) and sound.file is file)
    return sounds or (file,), sounds
