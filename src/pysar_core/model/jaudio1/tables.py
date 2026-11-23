"""Translate JAudio1 sound-table records into sounds and category sets.

load_table() binds records to files through TableFiles. Loaded records remain available as save templates because
some game fields have no editable equivalent. Category order follows the original record ranges.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.formats.jaudio import sound_table
from pysar_core.formats.jaudio.sound_table import SoundInfo, SoundTable
from pysar_core.model.files import SoundFile
from pysar_core.model.findings import Report
from pysar_core.model.items import Player, SequenceSound, Sound, SoundSet, StreamSound, called
from pysar_core.model.jaudio1.layout import Layout, SoundId
from pysar_core.sequence.commands import FULL_VOLUME

FORMAT_INDIRECT = 0x01
FORMAT_PITCH = 0x02
FORMAT_VOLUME = 0x04
EFFECT_NAME = "SE_{}_{:03}"
EFFECT_SET = "SE_{}"
SEQUENCE_NAME = "BGM_{}"
SEQUENCE_SET = "BGM"
STREAM_NAME = "STREAM_{}"
STREAM_SET = "STREAM"
TAKEN_NAME = "{}_{}"
# JAudio1 streams use one stereo track.
STREAM_TRACKS = 1


@dataclass(slots=True)
class TableFiles:
    """Resolve table indices to files and their display names.

    Callbacks return None for a missing resource. The optional named_engine index overrides a game's engine file ID.
    """

    engine: SoundFile | None
    sequence: Callable[[int], tuple[SoundFile, str] | None]
    stream: Callable[[int], tuple[SoundFile, str] | None]
    # Pikmin 2 selects its named engine file regardless of the record's resource number.
    named_engine: int | None = None
    # A tolerant report keeps records whose resource is missing as sounds without a file.
    report: Report = field(default_factory=Report)


@dataclass(slots=True)
class LoadedTable:
    sounds: list[Sound]
    sound_sets: list[SoundSet]
    players: list[Player]


def load_table(table: SoundTable, files: TableFiles, layout: Layout) -> LoadedTable:
    """Build category objects and record their original table positions for saving."""
    loaded = LoadedTable([], [], [])
    taken: set[str] = set()
    for category in _categories_in_order(table):
        name = set_name(category)
        player = Player(name)
        sound_set = SoundSet(name)
        layout.categories[id(sound_set)] = sound_set, category
        for index, record in enumerate(table.category(category)):
            sound = _sound(table, category, index, record, files, taken)
            sound.player = player
            sound_set.sounds.append(sound)
            layout.sounds[sound] = SoundId(game_id(category, index), category, index, record)
            layout.loaded_names[id(sound)] = sound.name or ""

        loaded.sounds += sound_set.sounds
        loaded.sound_sets.append(sound_set)
        loaded.players.append(player)

    return loaded


def _categories_in_order(table: SoundTable) -> list[int]:
    used = [index for index, found in enumerate(table.header.categories) if found.count]
    used.sort(key=lambda index: table.header.categories[index].first)
    position = 0
    for index in used:
        found = table.header.categories[index]
        if found.first != position:
            raise UnsupportedError(f"sound category {index!r} starts at record {found.first!r}, expected {position!r}")

        position += found.count

    if position != len(table.records):
        raise UnsupportedError(f"sound table has {len(table.records) - position!r} records outside its categories")

    return used


def set_name(category: int) -> str:
    if category == sound_table.SEQUENCE_CATEGORY:
        return SEQUENCE_SET

    if category == sound_table.STREAM_CATEGORY:
        return STREAM_SET

    return EFFECT_SET.format(category)


def game_id(category: int, index: int) -> int:
    if category == sound_table.SEQUENCE_CATEGORY:
        return sound_table.sound_id(sound_table.TYPE_SEQUENCE, index)

    if category == sound_table.STREAM_CATEGORY:
        return sound_table.sound_id(sound_table.TYPE_STREAM, index)

    return sound_table.sound_id(sound_table.TYPE_SE, index, category)


def _sound(
    table: SoundTable, category: int, index: int, record: SoundInfo, files: TableFiles, taken: set[str]
) -> Sound:
    info_format = format_of(table, category)
    resource = record.offset_no if info_format & FORMAT_INDIRECT else index
    sound: Sound
    if category == sound_table.SEQUENCE_CATEGORY:
        engine = files.engine
        found: tuple[SoundFile, str] | None
        if index == files.named_engine and engine is not None:
            found = engine, PurePosixPath(engine.external_path or "").name
        else:
            found = files.sequence(resource)

        if found is None:
            sound = SequenceSound(name=_free(sequence_name(index, None), index, taken), file=None, player=None)
            error = FormatError(
                f"sequence record {index!r} refers to missing BARC entry {resource!r}", code="bad-reference"
            )
            _missing(files.report, error, sound, f"entry {resource} of the sequence archive")
        else:
            file, name = found
            sound = SequenceSound(name=_free(name, index, taken), file=file, player=None)
    elif category == sound_table.STREAM_CATEGORY:
        stream = files.stream(resource)
        stream_file, name = (None, stream_name(index, None)) if stream is None else stream
        sound = StreamSound(
            name=_free(name, index, taken),
            file=stream_file,
            player=None,
            channel_count=0,
            track_flags=(1 << STREAM_TRACKS) - 1,
            fx_sends=[],
        )
        if info_format & FORMAT_PITCH:
            sound.pitch = record.pitch

        if stream is None:
            error = FormatError(
                f"stream record {index!r} refers to missing stream-list entry {resource!r}", code="bad-reference"
            )
            _missing(files.report, error, sound, f"entry {resource} of the stream list")
    else:
        name = EFFECT_NAME.format(category, index)
        sound = SequenceSound(name=_free(name, index, taken), file=files.engine, player=None)

    volume = record.volume[0] if info_format & FORMAT_VOLUME else FULL_VOLUME
    sound.volume = volume
    sound.player_priority = record.priority
    sound.game_switches = record.flag
    sound.user_params = []
    sound.sound_3d = None
    return sound


def _missing(report: Report, error: FormatError, sound: Sound, resource: str) -> None:
    report.damage(
        error,
        "dangling-file",
        f"{called(sound, start=True)} plays {resource} but it doesn't exist. It has no file.",
        (sound,),
    )


def format_of(table: SoundTable, category: int) -> int:
    header = table.header
    if category == sound_table.SEQUENCE_CATEGORY:
        return header.sequence_info_format

    if category == sound_table.STREAM_CATEGORY:
        return header.stream_info_format

    return header.se_info_format


def _free(name: str, index: int, taken: set[str]) -> str:
    free = name
    while free in taken:
        free = TAKEN_NAME.format(free, index)

    taken.add(free)
    return free


def sequence_name(index: int, stored: str | None) -> str:
    return stored or SEQUENCE_NAME.format(index)


def stream_name(index: int, stored: str | None) -> str:
    return stored or STREAM_NAME.format(index)
