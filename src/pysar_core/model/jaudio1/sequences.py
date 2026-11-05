"""Decode JAudio1 music and dispatch sound effects through their SE engine.

player_settings() derives the engine request for a sound-effect ID. Code inspection caches decoded engines while
their files remain unparsed at committed history revisions. Game profiles select dialects and scene track limits.
"""

import weakref
from typing import TYPE_CHECKING, Any, NamedTuple

from pysar_core.errors import PysarCoreError, RenderError
from pysar_core.formats.jaudio import aaf, scenes, sound_table
from pysar_core.model.files import Serialized
from pysar_core.model.items import SequenceSound, Sound, describe
from pysar_core.model.jaudio1.ids import categories_of, engine_file, place_of
from pysar_core.model.jaudio1.layout import Layout, layout_of
from pysar_core.sequence.commands import Command
from pysar_core.sequence.jaiseq.bytecode import Sequence, command_offsets, decode, kept_layout
from pysar_core.sequence.jaiseq.dialect import JaiDialect
from pysar_core.sequence.jaiseq.jaudio1.dialect import DIALECTS_1, JAUDIO1
from pysar_core.sequence.jaiseq.jaudio1.se import SeEngine, read_se_engine

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive
    from pysar_core.model.history import History


class _CachedEngine(NamedTuple):
    history: "weakref.ref[History]"
    revision: int
    snapshot: object
    engine: SeEngine


_engines: "weakref.WeakKeyDictionary[SoundArchive, _CachedEngine]" = weakref.WeakKeyDictionary()
_START = "start"


def player_settings(archive: "SoundArchive", sound: SequenceSound) -> dict[str, Any]:
    """Return the engine request used to trigger a sound effect.

    Returns:
        An empty mapping for ordinary music.
    """
    layout = layout_of(archive)
    found = place_of(archive, sound)
    if layout is None or found is None or not found.is_effect:
        return {}

    engine = se_engine(archive, layout, sound)
    try:
        return {"request": engine.request(found.category, found.index)}
    except ValueError as error:
        raise RenderError(
            f"cannot play {describe(sound)} through SE engine entry {found.category!r}/{found.index!r}"
        ) from error


def se_engine(archive: "SoundArchive", layout: Layout, sound: SequenceSound) -> SeEngine:
    """Decode the sound-effect engine for the current archive state.

    Returns:
        Shared read-only decoded code. Pending edits and parsed file contents bypass the cache.
    """
    file = sound.file
    if file is None or file.is_empty:
        raise RenderError(f"cannot play {describe(sound)} without SE engine data")

    history = archive.history
    kept = _engines.get(archive)
    snapshot = file.snapshot()
    if (
        kept is not None
        and not history.editing
        and not file.is_loaded
        and kept.history() is history
        and kept.revision == history.revision
        and kept.snapshot is snapshot
    ):
        return kept.engine

    placed = categories_of(archive)
    counts = [] if placed is None else placed.counts()
    try:
        data = Serialized().data(file)
        channels = scene_channels(layout)
        dialect = dialect_of(layout)
        engine = read_se_engine(data, counts, channels=channels, dialect=dialect)
    except PysarCoreError as error:
        raise RenderError(f"cannot decode the SE engine for {describe(sound)}") from error

    # Parsed contents can change without advancing the raw-data snapshot or history revision.
    if not history.editing and not file.is_loaded:
        kept = _CachedEngine(weakref.ref(history), history.revision, snapshot, engine)
        _engines[archive] = kept

    return engine


def is_se_engine(archive: "SoundArchive", sound: Sound) -> bool:
    layout = layout_of(archive)
    found = place_of(archive, sound)
    if layout is None or found is None:
        return False

    sequence = found.category == sound_table.SEQUENCE_CATEGORY
    return sequence and sound.file is not None and sound.file is engine_file(layout)


def decoded_code(archive: "SoundArchive", sound: SequenceSound) -> tuple[Sequence, list[int]] | None:
    """Return game-specific decoded code and its byte offsets.

    Returns:
        None when the ordinary JAudio1 decoder should be used.
    """
    engine = _engine_of(archive, sound)
    if engine is None:
        return _in_dialect(archive, sound)

    offsets = engine.offsets
    if offsets is None:
        offsets = command_offsets(engine.sequence)

    return engine.sequence, offsets


def se_code(archive: "SoundArchive", sound: SequenceSound) -> tuple[Sequence, Command] | None:
    """Return the engine code and entry command for one sound effect.

    Returns:
        None for ordinary music or an unavailable engine entry.
    """
    found = place_of(archive, sound)
    if found is None or not found.is_effect:
        return None

    engine = _engine_of(archive, sound)
    entry = None if engine is None else engine.entry(found.category, found.index)
    if engine is None or entry is None:
        return None

    return engine.sequence, entry


def _engine_of(archive: "SoundArchive", sound: SequenceSound) -> SeEngine | None:
    layout = layout_of(archive)
    if layout is None or sound.file is None or sound.file is not engine_file(layout):
        return None

    try:
        return se_engine(archive, layout, sound)
    except RenderError:
        return None


def dialect_of(layout: Layout | None) -> JaiDialect:
    named = None if layout is None else layout.game.sequence_dialect
    found = None if named is None else DIALECTS_1.get(named)
    return found or JAUDIO1


def _in_dialect(archive: "SoundArchive", sound: SequenceSound) -> tuple[Sequence, list[int]] | None:
    dialect = dialect_of(layout_of(archive))
    file = sound.file
    if dialect is JAUDIO1 or file is None or file.is_empty:
        return None

    try:
        sequence = decode(Serialized().data(file), {_START: 0}, dialect)
    except PysarCoreError as error:
        raise RenderError(f"cannot decode the sequence for {describe(sound)}") from error

    return sequence, kept_layout(sequence)[2]


def scene_channels(layout: Layout) -> list[int] | None:
    """Return track limits from a recognized scene table or None for the engine defaults."""
    data = layout.init_data.data_of(aaf.SOUND_SCENES)
    count = layout.table.se_category_max
    if data is None or not count:
        return None

    try:
        table = scenes.read_sound_scenes(data, count)
    except PysarCoreError:
        return None

    if not table.scenes:
        return None

    first = [category.track_count for category in table.scenes[0]]
    return first + [0] * (sound_table.SE_CATEGORY_COUNT - len(first))
