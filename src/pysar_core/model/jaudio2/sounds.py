"""Edit JAudio2 sounds together with their table groups.

The sound list and group membership change within one history edit. Categories map to the players assigned when the
sound table was loaded.
"""

from typing import TYPE_CHECKING, TypeVar

from pysar_core.errors import EditError
from pysar_core.model.edit_checks import contains, index_of
from pysar_core.model.items import Player, Sound, SoundSet, describe
from pysar_core.model.jaudio2.layout import Layout, layout_of

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

S = TypeVar("S", bound=Sound)


def add_sound(
    archive: "SoundArchive", sound: Sound, sound_set: SoundSet | None = None, index: int | None = None
) -> None:
    layout = _layout(archive)
    group = sound_set if sound_set is not None else group_of_category(archive, layout, sound.player)
    if not contains(archive.sound_sets, group) or not _is_group(layout, group):
        raise EditError(f"cannot add a sound to {describe(group)} outside the sound table")

    place = len(group.sounds) if index is None else index
    if not 0 <= place <= len(group.sounds):
        raise EditError(f"cannot insert sound at {place!r} in {describe(group)} with {len(group.sounds)!r} sounds")

    with archive.history.edit(f"Add {describe(sound)} to {describe(group)}"):
        archive.add(sound, _archive_place(archive, group, place))
        archive.history.insert(group.sounds, place, sound)


def remove_sound(archive: "SoundArchive", sound: Sound) -> None:
    groups = [each for each in archive.sound_sets if contains(each.sounds, sound)]
    with archive.history.edit(f"Remove {describe(sound)}"):
        for group in groups:
            archive.history.remove(group.sounds, sound)

        archive.remove(sound)


def duplicate_sound(archive: "SoundArchive", sound: S, name: str | None) -> S:
    layout = _layout(archive)
    group = next(
        (each for each in archive.sound_sets if contains(each.sounds, sound) and _is_group(layout, each)), None
    )
    with archive.history.edit(f"Duplicate {describe(sound)}"):
        copy = archive.duplicate(sound, name)
        if group is not None:
            archive.history.remove(archive.sounds, copy)
            archive.history.insert(archive.sounds, _archive_place(archive, group, len(group.sounds)), copy)
            archive.history.append(group.sounds, copy)

    return copy


def set_category(archive: "SoundArchive", sound: Sound, player: Player) -> None:
    layout = _layout(archive)
    group = group_of_category(archive, layout, player)
    if contains(group.sounds, sound):
        return

    old = [each for each in archive.sound_sets if contains(each.sounds, sound)]
    with archive.history.edit(f"Move {describe(sound)} to {describe(group)}"):
        for each in old:
            archive.history.remove(each.sounds, sound)

        archive.history.remove(archive.sounds, sound)
        place = _archive_place(archive, group, len(group.sounds))
        archive.history.insert(archive.sounds, place, sound)
        archive.history.append(group.sounds, sound)
        archive.set(sound, player=player)


def group_of_category(archive: "SoundArchive", layout: Layout, player: Player | None) -> SoundSet:
    for sound_set in archive.sound_sets:
        if layout.categories.get(sound_set) is player and player is not None:
            return sound_set

    raise EditError(f"cannot use {describe(player)} as a sound-table category")


def _is_group(layout: Layout, sound_set: SoundSet) -> bool:
    return any(contains(section.sets, sound_set) for section in layout.sections)


def _archive_place(archive: "SoundArchive", group: SoundSet, place: int) -> int:
    sounds = [each for each in group.sounds if contains(archive.sounds, each)]
    if not sounds:
        return len(archive.sounds)

    if place == 0:
        return index_of(archive.sounds, sounds[0])

    before = sounds[min(place, len(sounds)) - 1]
    return index_of(archive.sounds, before) + 1


def _layout(archive: "SoundArchive") -> Layout:
    layout = layout_of(archive)
    if layout is None:
        raise EditError("cannot edit sound-table groups without a loaded JAudio2 archive layout")

    return layout
