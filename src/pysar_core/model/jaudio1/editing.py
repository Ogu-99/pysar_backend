"""Add JAudio1 sounds without changing existing game sound IDs.

Music and streams join their category sets. New sound effects extend the SE engine's jump tables without moving
existing bytecode. Each public operation records its changes in the archive's undo history.
"""

from copy import deepcopy
from dataclasses import replace
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from pysar_core.convert.encoding import AudioSource, Loop, audio_of, encode_file
from pysar_core.errors import EditError, PysarCoreError, UnsupportedError
from pysar_core.formats import FileKind
from pysar_core.formats.jaudio import sound_table
from pysar_core.formats.jaudio.common import NAME_ENCODING, OFFSET_SIZE
from pysar_core.model.files import Serialized, SoundFile
from pysar_core.model.items import Player, SequenceSound, Sound, SoundSet, StreamSound, describe
from pysar_core.model.jaudio1.ids import categories_of, category_of, engine_file, place_of
from pysar_core.model.jaudio1.layout import STREAM_FOLDER, Layout, layout_of
from pysar_core.model.jaudio1.loading import declared
from pysar_core.model.jaudio1.saving import MAX_SEQUENCE_NAME, MAX_STREAM_NAME
from pysar_core.model.jaudio1.sequences import dialect_of, scene_channels
from pysar_core.model.jaudio1.tables import EFFECT_NAME, FORMAT_INDIRECT, FORMAT_VOLUME, format_of
from pysar_core.quality import Quality
from pysar_core.sequence.commands import FULL_VOLUME, Command
from pysar_core.sequence.jaiseq.bytecode import layout as layout_of_code
from pysar_core.sequence.jaiseq.commands import Instruction, JumpTable
from pysar_core.sequence.jaiseq.jaudio1.opcodes import Opcode1
from pysar_core.sequence.jaiseq.jaudio1.se import read_se_engine

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

# RET_F with condition 0 returns to the engine track immediately.
ALWAYS = 0


def sound_id(archive: "SoundArchive", sound: Sound) -> int | None:
    """Return None when the sound has no position in the game sound table."""
    found = place_of(archive, sound)
    return None if found is None else found.value


def add_sequence_sound(
    archive: "SoundArchive", name: str, data: bytes, *, like: SequenceSound | None = None
) -> SequenceSound:
    """Add a music sequence to the archive's BARC category.

    Args:
        name: ASCII BARC name of at most 13 bytes.
        like: Source of playback settings. None uses the category's last matching sound.
    """
    layout = _layout(archive)
    if layout.sequence_index is None:
        raise UnsupportedError("cannot add music to a JAudio1 RARC sequence archive")

    _check_name(archive, name, MAX_SEQUENCE_NAME, "the BARC")
    if not data:
        raise EditError(f"cannot add sequence {name!r} without command data")

    sound_set, player = _set_of(archive, layout, sound_table.SEQUENCE_CATEGORY)
    folder = layout.sequence_archive or ""
    paths = {file.external_path for file in archive.files}
    path = f"{folder}/{name}"
    number = 2
    while path in paths:
        path = f"{folder}/{name}_{number}"
        number += 1

    file = SoundFile(bytes(data), external_path=path, declared=declared(FileKind.SEQUENCE))
    sound = SequenceSound(name=name, file=file, player=player)
    template = _template_sound(sound_set, like, SequenceSound)
    with archive.history.edit(f"Add {describe(sound)}"):
        archive.add(file)
        _join(archive, layout, sound_set, sound, template)

    return sound


def add_stream_sound(
    archive: "SoundArchive",
    name: str,
    source: AudioSource,
    *,
    like: StreamSound | None = None,
    loop: Loop = True,
    quality: Quality = Quality.CONSOLE,
) -> StreamSound:
    """Encode audio and add an external stream in one history edit.

    Args:
        like: Source of playback settings. None uses the category's last matching sound.
    """
    layout = _layout(archive)
    if layout.streams is None:
        raise UnsupportedError("cannot add a stream: the archive has no stream list")

    if format_of(layout.table, sound_table.STREAM_CATEGORY) & FORMAT_INDIRECT:
        raise UnsupportedError("cannot add a stream to an indirect stream table")

    extension = FileKind.STREAM.extension(archive.family)
    _check_name(archive, f"{name}{extension}", MAX_STREAM_NAME, "the stream list")
    folder = _stream_folder(layout)
    path = f"{folder}/{name}{extension}"
    taken = {(file.external_path or "").casefold() for file in archive.files}
    if path.casefold() in taken:
        raise EditError(f"archive already has stream path {path!r}")

    audio = audio_of(source, loop, quality)
    try:
        data = encode_file(audio, FileKind.STREAM, archive.target, quality=quality)
    except (PysarCoreError, ValueError) as error:
        raise EditError(f"cannot encode audio for stream {name!r}") from error

    sound_set, player = _set_of(archive, layout, sound_table.STREAM_CATEGORY)
    file = SoundFile(data, external_path=path)
    sound = StreamSound(name=name, file=file, player=player, channel_count=0, track_flags=1)
    template = _template_sound(sound_set, like, StreamSound)
    with archive.history.edit(f"Add {describe(sound)}"):
        archive.add(file)
        _join(archive, layout, sound_set, sound, template)

    return sound


def add_sound_effect(archive: "SoundArchive", category: int, *, like: SequenceSound | None = None) -> SequenceSound:
    """Append a sound effect without moving existing SE engine code.

    Args:
        category: Existing sound-effect category in 0..15.
        like: Effect in the same category to copy. None creates a silent effect.
    """
    layout = _layout(archive)
    if not 0 <= category < sound_table.SE_CATEGORY_COUNT:
        raise EditError(f"sound-effect category must be in 0..15, got {category!r}")

    if not layout.table.header.categories[category].count:
        raise UnsupportedError(f"the SE engine has no tracks for sound-effect category {category!r}")

    engine = engine_file(layout)
    found = categories_of(archive)
    if engine is None or engine.is_empty or found is None:
        raise EditError("cannot add a sound effect: the archive's SE engine is missing")

    counts = found.counts()
    index = counts[category]
    liked = None if like is None else place_of(archive, like)
    if like is not None and (liked is None or liked.category != category):
        raise EditError(f"cannot copy {describe(like)} into sound-effect category {category!r}")

    liked_index = None if liked is None else liked.index
    data = _grown_engine(engine, counts, category, layout, liked_index)
    sound_set, player = _set_of(archive, layout, category)
    sound = SequenceSound(name=EFFECT_NAME.format(category, index), file=engine, player=player)
    sound.name = archive.free_name(sound, sound.name or "")
    template = _template_sound(sound_set, like, SequenceSound)
    with archive.history.edit(f"Add {describe(sound)}"):
        archive.replace_file_data(engine, data)
        _join(archive, layout, sound_set, sound, template)

    return sound


def _grown_engine(engine: SoundFile, counts: list[int], category: int, layout: Layout, liked: int | None) -> bytes:
    data = bytes(Serialized().data(engine))
    try:
        channels = scene_channels(layout)
        dialect = dialect_of(layout)
        decoded = read_se_engine(data, counts, channels=channels, dialect=dialect)
        same, _, offsets = layout_of_code(decoded.sequence)
    except PysarCoreError as error:
        raise EditError("cannot decode the SE engine for a new sound effect") from error

    if same != data:
        raise UnsupportedError("cannot extend the SE engine because its decoded code does not serialize unchanged")

    table = decoded.tables[category]
    if table is None or len(table.targets) != counts[category]:
        raise EditError(f"the SE engine has no matching jump table for category {category!r}")

    sequence = decoded.sequence
    count = len(sequence.commands)
    silent = next((each for each in table.targets if _is_silent(each)), None)
    target: Command
    if liked is not None:
        target = table.targets[liked]
    elif silent is not None:
        target = silent
    else:
        target = Instruction(opcode=Opcode1.RET_F, operands=(ALWAYS,))
        sequence.commands.append(target)

    jumping = 0
    if sequence.commands[-1] is table:
        # A previously appended table can grow in place.
        table.targets.append(target)
    else:
        grown = JumpTable([*table.targets, target])
        sequence.commands.append(grown)
        for item in sequence.commands:
            operands = item.operands if isinstance(item, Instruction) else ()
            if isinstance(item, Instruction) and any(each is table for each in operands):
                item.operands = tuple(grown if each is table else each for each in operands)
                jumping += 1

    try:
        new, _, moved = layout_of_code(sequence)
    except PysarCoreError as error:
        raise EditError(f"cannot extend the SE engine for category {category!r}") from error

    # Existing offsets must stay fixed. Only pointers to the relocated jump table may change.
    changed = sum(old != byte for old, byte in zip(data, new, strict=False))
    if moved[:count] != offsets or changed > OFFSET_SIZE * jumping:
        raise UnsupportedError("extending the SE engine would alter existing code or offsets")

    return new


def _is_silent(command: Command) -> bool:
    if not isinstance(command, Instruction) or command.opcode != Opcode1.RET_F:
        return False

    return command.operands == (ALWAYS,)


def _layout(archive: "SoundArchive") -> Layout:
    layout = layout_of(archive)
    if layout is None:
        raise EditError("cannot add sounds without a loaded JAudio1 archive")

    return layout


def _set_of(archive: "SoundArchive", layout: Layout, category: int) -> tuple[SoundSet, Player | None]:
    for sound_set in archive.sound_sets:
        if category_of(layout, sound_set) == category:
            players = [sound.player for sound in sound_set.sounds]
            return sound_set, next((each for each in players if each), None)

    raise EditError(f"archive has no sound set for category {category!r}")


def _template_sound(sound_set: SoundSet, like: Sound | None, kind: type[Sound]) -> Sound | None:
    if like is not None:
        return like

    return next((each for each in reversed(sound_set.sounds) if isinstance(each, kind)), None)


def _join(archive: "SoundArchive", layout: Layout, sound_set: SoundSet, sound: Sound, template: Sound | None) -> None:
    category = category_of(layout, sound_set)
    record = None
    if template is not None:
        _take_settings(sound, template)
        known = layout.id_of(template)
        record = known.record if known is not None else None
        given = layout.templates.get(id(template))
        if record is None and given is not None and given[0] is template:
            record = given[1]
    elif category is not None:
        old = layout.table.category(category)
        record = old[-1] if old else None
        if record is not None:
            _record_settings(layout, category, sound, record)

    archive.add(sound)
    archive.history.insert(sound_set.sounds, len(sound_set.sounds), sound)
    if record is not None:
        layout.templates[id(sound)] = sound, replace(record)


def _take_settings(sound: Sound, template: Sound) -> None:
    names = ("volume", "player_priority", "game_switches")
    for name in names:
        setattr(sound, name, deepcopy(getattr(template, name)))

    if isinstance(sound, StreamSound) and isinstance(template, StreamSound):
        sound.pitch = template.pitch


def _record_settings(layout: Layout, category: int, sound: Sound, record: sound_table.SoundInfo) -> None:
    info_format = format_of(layout.table, category)
    sound.volume = record.volume[0] if info_format & FORMAT_VOLUME else FULL_VOLUME
    sound.player_priority = record.priority
    sound.game_switches = record.flag


def _check_name(archive: "SoundArchive", name: str, longest: int, where: str) -> None:
    try:
        raw = name.encode(NAME_ENCODING)
    except UnicodeEncodeError as error:
        raise EditError(f"{where} requires an ASCII name, got {name!r}") from error

    if not raw or len(raw) > longest or b"\0" in raw:
        raise EditError(f"{where} requires 1..{longest!r} ASCII bytes without NUL, got {name!r}")

    stem = PurePosixPath(name).stem if where == "the stream list" else name
    if archive.sound(stem) is not None:
        raise EditError(f"archive already has a sound {stem!r}")


def _stream_folder(layout: Layout) -> str:
    for file in layout.stream_files:
        if file.external_path is not None:
            return PurePosixPath(file.external_path).parent.as_posix()

    return STREAM_FOLDER
