"""Resolve game-specific music layers and sound metadata.

Queries combine the detected profile with optional Info tables. File-derived metadata is cached by archive directory.
Inferred music pairings use current sound names so edits take effect immediately. Cached tables remain read-only.
"""

import weakref
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from pysar_core.formats import bcsv
from pysar_core.formats.jaudio import cit
from pysar_core.model.items import SequenceSound, Sound
from pysar_core.model.jaudio2.layout import layout_of
from pysar_core.model.jaudio_game.info import GameTables, read_folder
from pysar_core.model.jaudio_game.profiles import (
    FADE_OUT,
    KEEP_TRACK,
    MUTE,
    GameProfile,
    MusicStates,
    MuteState,
    StageMusic,
    game_profile,
)
from pysar_core.platform import Family

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

BGM_PARAM = "BgmParam"
MULTI_BGM_INFO = "MultiBgmInfo"
STAGE_BGM_INFO = "StageBgmInfo"
SCENARIO_BGM_INFO = "ScenarioBgmInfo"
SOUND_ID_TO_INST_LIST = "SoundIdToInstList"
ACTION_SOUND = "ActionSound"
STAGE_CHANGES = 6
# SoundIdToInstList packs a group above its 16-bit sound index.
GROUP_SHIFT = 16
# Instrument numbers pack an 8-bit program below an 8-bit bank.
BANK_SHIFT = 8
BYTE = 0xFF

_Number = TypeVar("_Number", int, float)


@dataclass(frozen=True, slots=True)
class MultiBgm:
    """Sequence and stream layers played together by a game.

    Attributes:
        loop_start: Stream loop start in sample frames. None means unspecified.
        loop_end: Stream loop end in sample frames. None means unspecified.
    """

    name: str
    sequence: str
    stream: str
    beat_ratio: float | None = None
    intro_beats: int | None = None
    loop_beats: int | None = None
    loop_start: int | None = None
    loop_end: int | None = None


@dataclass(frozen=True, slots=True)
class Instrument:
    name: str
    bank: int
    program: int


@dataclass(slots=True)
class _Record:
    folder: Path | None
    tables: GameTables | None
    multi_bgms: dict[str, MultiBgm] | None = None
    stages: list[StageMusic] | None = None
    instruments: dict[int, list[Instrument]] | None = None
    actions: dict[str, list[dict[str, Any]]] | None = None
    volumes: dict[str, int] | None = None


_records: "weakref.WeakKeyDictionary[SoundArchive, _Record]" = weakref.WeakKeyDictionary()


def game_tables(archive: "SoundArchive") -> GameTables | None:
    """Return cached Info data. Missing save-as companions retain the previously found tables."""
    return _record(archive).tables


def _record(archive: "SoundArchive") -> _Record:
    directory = archive.directory
    folder = None if directory is None else directory.absolute()
    record = _records.get(archive)
    if record is not None and record.folder == folder:
        return record

    profile = game_profile(archive)
    tables = None
    if folder is not None and profile is not None and profile.info_folder:
        tables = read_folder(folder, profile.info_folder)

    # Save-as destinations may omit the game's unchanged Info files.
    if tables is None and record is not None:
        tables = record.tables

    record = _Record(folder, tables)
    _records[archive] = record
    return record


def _profile(archive: "SoundArchive") -> GameProfile | None:
    if archive.family is not Family.JAUDIO2:
        return None

    return game_profile(archive)


def _rows(archive: "SoundArchive", name: str) -> list[dict[str, Any]]:
    tables = game_tables(archive)
    table = None if tables is None else tables.table(name)
    return [] if table is None else list(table.records())


def bgm_volume(archive: "SoundArchive", sound: Sound) -> int | None:
    if _profile(archive) is None:
        return None

    record = _record(archive)
    if record.volumes is None:
        record.volumes = {
            str(row.get("SoundIdName")): int(row.get("Volume", 0))
            for row in _rows(archive, BGM_PARAM)
            if isinstance(row.get("Volume"), int)
        }

    return record.volumes.get(_name(sound))


def multi_bgms(archive: "SoundArchive") -> dict[str, MultiBgm]:
    """Return table-defined pairings or infer them from current sound names. Treat the result as read-only."""
    profile = _profile(archive)
    if profile is None:
        return {}

    record = _record(archive)
    if record.multi_bgms is None:
        record.multi_bgms = _table_multi_bgms(archive)

    names = profile.multi_bgm_names
    # Name-derived pairings must reflect edits even inside an unfinished transaction.
    if not record.multi_bgms and names is not None:
        return _named_multi_bgms(archive, names)

    return record.multi_bgms


def _table_multi_bgms(archive: "SoundArchive") -> dict[str, MultiBgm]:
    found = {}
    for row in _rows(archive, MULTI_BGM_INFO):
        name = str(row.get("MultiBgmName", ""))
        found[name] = MultiBgm(
            name,
            str(row.get("BgmName", "")),
            str(row.get("StreamName", "")),
            _number(row.get("BeatRatio"), float),
            _number(row.get("IntoBeat"), int),
            _number(row.get("LoopBeat"), int),
            _number(row.get("LoopStartSample"), int),
            _number(row.get("LoopEndSample"), int),
        )

    return found


def _name(sound: Sound) -> str:
    return sound.name or ""


def _number(value: object, kind: type[_Number]) -> _Number | None:
    return kind(value) if isinstance(value, int | float) else None


def _named_multi_bgms(archive: "SoundArchive", names: tuple[str, str, str]) -> dict[str, MultiBgm]:
    multi, sequence, stream = names
    known = {_name(sound) for sound in archive.sounds}
    found = {}
    for sound in archive.sounds:
        name = _name(sound)
        if not isinstance(sound, SequenceSound) or not name.startswith(multi):
            continue

        rest = name[len(multi) :]
        parts = (sequence + rest, stream + rest)
        if all(part in known for part in parts):
            found[name] = MultiBgm(name, *parts)

    return found


def multi_bgm_of(archive: "SoundArchive", sound: Sound) -> MultiBgm | None:
    return multi_bgms(archive).get(_name(sound))


def multi_bgms_with(archive: "SoundArchive", sound: Sound) -> list[MultiBgm]:
    name = _name(sound)
    return [multi for multi in multi_bgms(archive).values() if name in (multi.sequence, multi.stream)]


def music_states(archive: "SoundArchive", sound: Sound) -> MusicStates | None:
    profile = _profile(archive)
    if profile is None:
        return None

    names = {_name(sound)}
    multi = multi_bgm_of(archive, sound)
    if multi is not None:
        names.add(multi.sequence)

    for states in profile.music_states:
        if states.music & names:
            return states

    return None


def muted_in(state: MuteState, rhythmic: bool) -> list[int]:
    """Resolve a state's initial mute mask. Rhythm music keeps an unchanged chord track muted."""
    muted = []
    for track in range(len(state.tracks)):
        done = state.track_state(track)
        if done in (FADE_OUT, MUTE) or (done == KEEP_TRACK and rhythmic and not track):
            muted.append(track)

    return muted


def start_muted(archive: "SoundArchive", sound: Sound, rhythmic: bool) -> list[int] | None:
    states = music_states(archive, sound)
    if states is None or not states.states:
        return None

    return muted_in(states.states[0], rhythmic)


def stage_music(archive: "SoundArchive") -> list[StageMusic]:
    profile = _profile(archive)
    if profile is None:
        return []

    record = _record(archive)
    if record.stages is not None:
        return record.stages

    stages = []
    for row in _rows(archive, SCENARIO_BGM_INFO):
        music = str(row.get("BgmIdName", ""))
        if music:
            scenario = _number(row.get("ScenarioNo"), int)
            stages.append(StageMusic(str(row.get("StageName")), music, scenario))

    for row in _rows(archive, STAGE_BGM_INFO):
        for change in range(STAGE_CHANGES):
            music = str(row.get(f"ChangeBgmIdName{change}") or "")
            state = _number(row.get(f"ChangeBgmState{change}"), int)
            if music:
                stage = str(row.get("StageName"))
                state = None if state is None or state < 0 else state
                stages.append(StageMusic(stage, music, change=change, state=state))

    if not stages:
        stages = list(profile.stage_music)

    record.stages = stages
    return stages


def stages_of(archive: "SoundArchive", sound: Sound) -> list[tuple[StageMusic, str | None]]:
    names: dict[str, str | None] = {_name(sound): None}
    for multi in multi_bgms_with(archive, sound):
        names.setdefault(multi.name, multi.name)

    return [(music, names[music.music]) for music in stage_music(archive) if music.music in names]


def chord_table_of(archive: "SoundArchive", sound: Sound) -> tuple[str, cit.Cit] | None:
    chord = sound.chord_table if isinstance(sound, SequenceSound) else None
    if chord is None or _profile(archive) is None:
        return None

    tables = game_tables(archive)
    table = None if tables is None else tables.chords(chord)
    if table is None or tables is None:
        return None

    return tables.chord_files().get(chord, str(chord)), table


def sound_number(archive: "SoundArchive", sound: Sound) -> tuple[int, int, int] | None:
    """Return section and group indices followed by the sound's index. Missing sounds return None."""
    layout = layout_of(archive)
    if layout is None:
        return None

    for section_index, section in enumerate(layout.sections):
        for group_index, sound_set in enumerate(section.sets):
            for index, each in enumerate(sound_set.sounds):
                if each is sound:
                    return section_index, group_index, index

    return None


def group_of(archive: "SoundArchive", sound: Sound) -> str | None:
    number = sound_number(archive, sound)
    layout = layout_of(archive)
    if number is None or layout is None:
        return None

    section, group, _ = number
    return layout.sections[section].sets[group].name


def instruments_of(archive: "SoundArchive", sound: Sound) -> list[Instrument]:
    if _profile(archive) is None:
        return []

    record = _record(archive)
    if record.instruments is None:
        found: dict[int, list[Instrument]] = defaultdict(list)
        for row in _rows(archive, SOUND_ID_TO_INST_LIST):
            program = int(row.get("BankProgNo", 0)) & 0xFFFF
            instrument = Instrument(str(row.get("BankProgNoName", "")), program >> BANK_SHIFT & BYTE, program & BYTE)
            found[int(row.get("SoundId", 0))].append(instrument)

        record.instruments = dict(found)

    number = sound_number(archive, sound)
    if number is None or number[0] != 0:
        return []

    _, group, index = number
    return record.instruments.get(group << GROUP_SHIFT | index, [])


def actions_of(archive: "SoundArchive", sound: Sound) -> list[dict[str, Any]]:
    if _profile(archive) is None:
        return []

    record = _record(archive)
    if record.actions is None:
        found: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in _rows(archive, ACTION_SOUND):
            found[str(row.get("SoundLabel", ""))].append(row)

        record.actions = dict(found)

    return record.actions.get(_name(sound), [])


def table_summary(archive: "SoundArchive") -> list[tuple[str, int, list[str]]]:
    tables = game_tables(archive)
    if tables is None:
        return []

    summary = []
    for name in tables.table_names():
        table = tables.table(name)
        if isinstance(table, bcsv.Bcsv):
            summary.append((name, len(table.rows), table.names))

    return summary
