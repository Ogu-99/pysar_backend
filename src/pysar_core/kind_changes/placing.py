"""Replace a sound without changing its archive ID.

put_in_place() updates provenance and redirects group loads to the replacement. On newer platforms it also splits sound
sets around the changed entry. Wave sounds receive the sound set needed to locate their wave archives.
"""

from pysar_core.formats.nw.grp import LoadFlag
from pysar_core.model import SoundArchive, provenance
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.edit_checks import contains
from pysar_core.model.items import Group, GroupLoad, SequenceSound, Sound, SoundSet, WaveSound
from pysar_core.model.sound_sets import new_wave_sound_set


def put_in_place(archive: SoundArchive, old: Sound, new: Sound) -> None:
    """Replace a sound entry and update sound sets and group loads.

    The caller must already hold a history edit.
    """
    covering = _covering_loads(archive, old)
    index = next(index for index, each in enumerate(archive.sounds) if each is old)
    archive.history.replace(archive.sounds, index, new)
    if archive.provenance.added(old):
        provenance.mark(archive, new)

    for sound_set in _sets_of(archive, old):
        _leave_set(archive, sound_set, old)

    loaded: Sound | SoundSet | None = None
    if isinstance(new, SequenceSound):
        loaded = new
    elif isinstance(new, WaveSound) and capabilities_of(archive).sound_sets:
        loaded = new_wave_sound_set(archive, new)

    for group, load in covering:
        _load_instead(archive, group, load, old, loaded)


def _covering_loads(archive: SoundArchive, old: Sound) -> list[tuple[Group, GroupLoad]]:
    sets = _sets_of(archive, old)
    return [
        (group, load)
        for group in archive.groups
        for load in group.loads
        if load.item is old or any(load.item is each for each in sets)
    ]


def _sets_of(archive: SoundArchive, sound: Sound) -> list[SoundSet]:
    return [each for each in archive.sound_sets if contains(each.sounds, sound)]


def _leave_set(archive: SoundArchive, sound_set: SoundSet, old: Sound) -> None:
    sounds = sound_set.sounds
    position = next(index for index, each in enumerate(sounds) if each is old)

    # Only removing a middle entry splits the contiguous sound-set range.
    after = sounds[position + 1 :] if position else []
    for sound in [old, *after]:
        archive.history.remove(sounds, sound)

    if after:
        name = sound_set.name
        rest = SoundSet(None, after, list(sound_set.wave_archives))
        rest.name = None if name is None else archive.free_name(rest, name)
        archive.add(rest)
        for group in archive.groups:
            for load in list(group.loads):
                if load.item is sound_set:
                    _add_load(archive, group, GroupLoad(rest, load.parts))

    # Empty wave-sound sets retain their WSD file even without sound entries.
    if not sounds and isinstance(old, WaveSound) and sound_set.file is None:
        archive.set(sound_set, file=old.file)


def _load_instead(
    archive: SoundArchive, group: Group, load: GroupLoad, old: Sound, loaded: Sound | SoundSet | None
) -> None:
    loads = group.loads
    if load.item is old:
        if loaded is None:
            archive.history.remove(loads, load)
        else:
            archive.set(load, item=loaded, parts=_parts(load.parts, loaded))
    elif loaded is not None and not any(each.item is loaded for each in loads):
        _add_load(archive, group, GroupLoad(loaded, _parts(load.parts, loaded)))


def _add_load(archive: SoundArchive, group: Group, load: GroupLoad) -> None:
    archive.history.append(group.loads, load)
    provenance.mark(archive, load)


def _parts(parts: LoadFlag, loaded: Sound | SoundSet) -> LoadFlag:
    if parts == LoadFlag.ALL:
        return LoadFlag.ALL

    wave_archives = parts & LoadFlag.WARC
    if isinstance(loaded, SequenceSound):
        return LoadFlag.SEQ | LoadFlag.BANK | wave_archives

    return LoadFlag.WSD | wave_archives
