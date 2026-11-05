"""Translate JAudio2 sound tables into editable model items.

Each table group becomes a sound set. Sound effects get a player per group while other groups share the player for their
section.
"""

from collections.abc import Callable
from dataclasses import dataclass, field

from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.formats.jaudio import bsft, bst, bstn
from pysar_core.formats.jaudio.bsc import Bsc
from pysar_core.model.capabilities import JAUDIO2_TRACK_FLAGS
from pysar_core.model.files import SoundFile, StoredFile
from pysar_core.model.items import Player, SequenceSound, Sound, SoundSet, StreamSound
from pysar_core.model.jaudio2.layout import Layout, Section

MADE_UP_SECTION = "SECTION_{}"
MADE_UP_GROUP = "GROUP_{}_{}"
MADE_UP_SOUND = "SOUND_{}_{}_{}"


@dataclass(slots=True)
class TableFiles:
    collection: SoundFile | None
    starts: Bsc | None
    sequence: Callable[[int], SoundFile]
    stream: Callable[[str], SoundFile]
    # Embedded BMS commands are keyed by sound ID rather than a RARC file ID.
    static: dict[int, StoredFile] = field(default_factory=dict)
    stream_table: bsft.Bsft | None = None


@dataclass(slots=True)
class LoadedTable:
    sounds: list[Sound]
    sound_sets: list[SoundSet]
    players: list[Player]


def load_table(table: bst.Bst, names: bstn.Bstn | None, files: TableFiles, layout: Layout) -> LoadedTable:
    _check_names(table, names)
    loaded = LoadedTable([], [], [])
    taken: set[str] = set()
    for section_index, section in enumerate(table.sections):
        named = names.sections[section_index] if names else None
        section_name = named.name if named else MADE_UP_SECTION.format(section_index)
        effects = _holds_effects(section)
        recorded = Section(section_name, effects=effects)
        shared = None if effects else Player(section_name)
        for group_index, group in enumerate(section.groups):
            ids = (section_index, group_index)
            stored_name = _group_name(names, *ids)
            group_name = _free_name(stored_name, section_name, taken)
            player = shared or Player(group_name)
            sound_set = SoundSet(group_name)
            if group_name != stored_name:
                layout.group_names[sound_set] = (group_name, stored_name)
            layout.categories[sound_set] = player
            if group.data is not None:
                layout.group_data[sound_set] = group.data
            for index, record in enumerate(group.sounds):
                name = _sound_name(names, *ids, index)
                place = (section_index, group_index, index)
                sound = _sound(record, name, player, files, place)
                sound_set.sounds.append(sound)
                layout.records[sound] = record

            if player is not shared:
                loaded.players.append(player)

            loaded.sounds += sound_set.sounds
            loaded.sound_sets.append(sound_set)
            recorded.sets.append(sound_set)

        if shared is not None and section.groups:
            loaded.players.append(shared)

        layout.sections.append(recorded)

    return loaded


def _free_name(name: str, section: str, taken: set[str]) -> str:
    found = name
    if found in taken:
        found = f"{section}_{name}"
        count = 1
        while found in taken:
            count += 1
            found = f"{section}_{name}_{count}"

    taken.add(found)
    return found


def _check_names(table: bst.Bst, names: bstn.Bstn | None) -> None:
    if names is None:
        return

    shape = [[len(group.sounds) for group in each.groups] for each in table.sections]
    named = [[len(group.names) for group in each.groups] for each in names.sections]
    if shape != named:
        raise FormatError("cannot match sound-table names to the section and group sizes")


def _holds_effects(section: bst.BstSection) -> bool:
    kinds = {bst.kind_of(sound) for group in section.groups for sound in group.sounds}
    if bst.KIND_EFFECT in kinds and len(kinds) > 1:
        raise UnsupportedError("cannot load a sound-table section mixing sound effects with music or streams")

    return kinds == {bst.KIND_EFFECT}


def _group_name(names: bstn.Bstn | None, section: int, group: int) -> str:
    if names is None:
        return MADE_UP_GROUP.format(section, group)

    return names.sections[section].groups[group].name


def _sound_name(names: bstn.Bstn | None, section: int, group: int, index: int) -> str:
    if names is None:
        return MADE_UP_SOUND.format(section, group, index)

    return names.name(section, group, index)


def _sound(record: bst.Sound, name: str, player: Player, files: TableFiles, place: tuple[int, int, int]) -> Sound:
    kind = bst.kind_of(record)
    sound: Sound
    if kind == bst.KIND_EFFECT:
        collection, start = _effect_start(files, *place[1:], name)
        sound = SequenceSound(
            name=name,
            file=collection,
            player=player,
            start_offset=start,
            game_switches=_switches(record),
            audible_switches=getattr(record, "audible_sw", 0),
        )
    elif kind == bst.KIND_MUSIC:
        sound = SequenceSound(
            name=name,
            file=_music_file(record, files, place, name),
            player=player,
            game_switches=_switches(record),
            chord_table=_chord_table(record),
        )
    elif kind == bst.KIND_STREAM:
        sound = StreamSound(
            name=name,
            file=files.stream(_stream_path(record, files, place[2], name)),
            player=player,
            channel_count=0,
            track_flags=JAUDIO2_TRACK_FLAGS,
            fx_sends=[],
            channel_control=getattr(record, "channel_ctrl", None),
        )
    else:
        raise UnsupportedError(f"cannot load sound {name!r} with unsupported BST type {bst.type_of(record)!r}")

    # Model defaults target NintendoWare. JAudio2 omits these fields.
    sound.volume = record.volume
    sound.player_priority = played_priority(record)
    sound.user_params = []
    sound.sound_3d = None
    return sound


def played_priority(record: bst.Sound) -> int:
    if isinstance(record, bst.TableItem) and bst.kind_of(record) == bst.KIND_EFFECT:
        return record.priority_2

    return record.priority


def _switches(record: bst.Sound) -> int:
    if isinstance(record, bst.TableItem):
        return record.sw_bit

    return getattr(record, "sound_sw", 0)


def _chord_table(record: bst.Sound) -> int | None:
    chord = getattr(record, "chord_res_id", bst.NO_CHORD)
    return None if chord == bst.NO_CHORD else chord


def sound_id(place: tuple[int, int, int]) -> int:
    section, group, index = place
    return section << 24 | group << 16 | index


def _music_file(record: bst.Sound, files: TableFiles, place: tuple[int, int, int], name: str) -> SoundFile:
    held = files.static.get(sound_id(place))
    if isinstance(held, SoundFile):
        return held

    if isinstance(record, bst.BgmSound):
        return files.sequence(record.resource_id)

    if isinstance(record, bst.TableItem):
        return files.sequence(record.seq_resource_id)

    raise FormatError(f"cannot load music {name!r} without a sequence resource")


def _stream_path(record: bst.Sound, files: TableFiles, index: int, name: str) -> str:
    if isinstance(record, bst.StreamSound):
        return record.path

    table = files.stream_table
    if table is None or index >= len(table.paths):
        raise FormatError(f"cannot load stream {name!r}: stream-file table has no path at index {index!r}")

    return table.paths[index]


def _effect_start(files: TableFiles, group: int, index: int, name: str) -> tuple[SoundFile, int]:
    collection, starts = files.collection, files.starts
    if collection is None or starts is None:
        raise FormatError(f"cannot load sound effect {name!r} without an SE collection")

    if group >= len(starts.groups) or index >= len(starts.groups[group]):
        raise FormatError(f"cannot load sound effect {name!r}: SE collection has no entry {(group, index)!r}")

    return collection, starts.groups[group][index]
