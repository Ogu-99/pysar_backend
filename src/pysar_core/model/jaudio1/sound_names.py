"""Apply optional JAudio1 sound-name tables from ASN companion files.

attach_names() accepts a table only when its IDs and category layout match the loaded AAF. Generated names remain
available for unnamed records. Duplicate supplied names receive deterministic suffixes.
"""

from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from pysar_core.errors import PysarCoreError
from pysar_core.formats.jaudio import sound_names, sound_table
from pysar_core.model.jaudio1.layout import Layout
from pysar_core.model.jaudio_game.discovery import FolderIndex

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

NAMES_SUFFIX = ".asn"
TAKEN_NAME = "{}_{}"


def attach_names(archive: "SoundArchive", index: FolderIndex, layout: Layout) -> None:
    """Apply the first matching optional name table without recording edits."""
    for path in index.paths:
        if PurePosixPath(path).suffix.casefold() != NAMES_SUFFIX or "/" in path:
            continue

        try:
            names = sound_names.read((index.folder / path).read_bytes())
        except (OSError, PysarCoreError):
            continue

        if _fits(names, layout):
            _apply(archive, layout, names)
            layout.names = names
            layout.names_path = path
            return


def _fits(names: sound_names.SoundNames, layout: Layout) -> bool:
    table = layout.table
    if len(names.sounds) != len(table.records):
        return False

    for category, named in zip(table.header.categories, names.categories, strict=False):
        if (category.count, category.first) != (named.count, named.first):
            return False

    for sound_id in layout.sounds.values():
        position = table.header.categories[sound_id.category].first + sound_id.index
        if not _same_sound(names.sounds[position].sound_id, sound_id.value):
            return False

    return True


def _same_sound(stored: int, value: int) -> bool:
    shift, mask = sound_table.CATEGORY_SHIFT, sound_table.CATEGORY_MASK
    kind = stored >> sound_table.TYPE_SHIFT
    if kind != value >> sound_table.TYPE_SHIFT:
        return False

    index = sound_table.INDEX_MASK
    if stored & index != value & index:
        return False

    effect = kind == sound_table.TYPE_SE
    return not effect or stored >> shift & mask == value >> shift & mask


def _apply(archive: "SoundArchive", layout: Layout, names: sound_names.SoundNames) -> None:
    table = layout.table
    renamed = {
        sound: names.sounds[table.header.categories[sound_id.category].first + sound_id.index].name
        for sound, sound_id in layout.sounds.items()
    }
    taken = {sound.name for sound in archive.sounds if not renamed.get(sound)}
    for sound in archive.sounds:
        name = renamed.get(sound)
        if not name:
            continue

        while name in taken:
            name = TAKEN_NAME.format(name, layout.sounds[sound].index)

        taken.add(name)
        sound.name = name
        layout.loaded_names[id(sound)] = name

    for sound_set, category in layout.categories.values():
        label = names.categories[category].label()
        if not label or label == sound_names.NO_NAME:
            continue

        sounds = sound_set.sounds
        players = {sound.player for sound in sounds if sound.player is not None}
        sound_set.name = label
        for player in players:
            player.name = label
