"""Adapt sound and instrument edits to JSON-RPC.

These methods import files and create or copy archive items through public handles. AudioEncoding carries WAV conversion
settings. Returned references belong to the destination archive and remain valid across undo.
"""

from dataclasses import dataclass
from typing import Any

from pysar_core.convert.encoding import Loop, SampleFormat
from pysar_core.errors import ArgumentError
from pysar_core.handles import (
    Bank,
    Fidelity,
    Group,
    Item,
    Player,
    SequenceSound,
    Sound,
    StreamSound,
    WaveArchive,
    WaveSound,
    Zone,
)
from pysar_core.host.context import Context
from pysar_core.host.sequence_methods import variation_of
from pysar_core.host.values import JSON
from pysar_core.quality import Quality
from pysar_core.sounds.banks import DEFAULT_ORIGINAL_KEY

KINDS: dict[str, type[Sound[Any]]] = {"sequence": SequenceSound, "wave": WaveSound, "stream": StreamSound}


@dataclass(frozen=True, slots=True)
class AudioEncoding:
    """Select how imported audio becomes a native file.

    Args:
        loop: True preserves the source loop. False removes it. A pair sets start and end sample indexes.
    """

    loop: Loop = True
    sample_format: SampleFormat | None = None
    quality: Quality = Quality.CONSOLE


DEFAULT_ENCODING = AudioEncoding()


def programs(ctx: Context, bank: int) -> JSON:
    found = ctx.item(bank, Bank)
    archive = found.archive
    return {
        "programs": [
            {"number": program.number, "zones": ctx.json(program.zones, archive)} for program in found.programs
        ],
        "waves": [ctx.json(summary, archive) for summary in found.waves],
    }


def set_program(ctx: Context, bank: int, number: int, zones: list[Zone]) -> JSON:
    found = ctx.item(bank, Bank)
    ctx.editable(found.archive)
    found.programs[number].set(zones)
    return programs(ctx, bank)


def move_program(ctx: Context, bank: int, number: int, to: int) -> JSON:
    found = ctx.item(bank, Bank)
    ctx.editable(found.archive)
    found.programs[number].move(to)
    return programs(ctx, bank)


def add_wave_program(
    ctx: Context,
    bank: int,
    number: int,
    path: str,
    key: int = DEFAULT_ORIGINAL_KEY,
    encoding: AudioEncoding = DEFAULT_ENCODING,
) -> JSON:
    """Map a WAV file across the keyboard with key as its original pitch."""
    found = ctx.item(bank, Bank)
    ctx.editable(found.archive)
    found.programs.add(
        number, path, key=key, loop=encoding.loop, sample_format=encoding.sample_format, quality=encoding.quality
    )
    return programs(ctx, bank)


def instrument_wave(ctx: Context, bank: int, wave_archive: int, index: int) -> JSON:
    found = ctx.item(bank, Bank)
    waves = ctx.item(wave_archive, WaveArchive)
    ctx.editable(found.archive)
    return found.instrument_wave(waves.waves[index])


def add_bank(ctx: Context, archive: int, name: str | None, index: int | None = None) -> JSON:
    found = ctx.editable(ctx.archive(archive))
    return ctx.described(found.banks.add(name, index=index))


def import_into(ctx: Context, item: int, path: str, encoding: AudioEncoding = DEFAULT_ENCODING) -> JSON:
    found = ctx.item(item, Item)
    if not isinstance(found, Sound | Bank | WaveArchive):
        raise ArgumentError(f"handle {item!r} must refer to a sound or instrument bank or wave archive")

    ctx.editable(found.archive)
    return found.import_file(path, loop=encoding.loop, sample_format=encoding.sample_format, quality=encoding.quality)


def new_wave_sound(
    ctx: Context,
    archive: int,
    values: JSON,
    path: str,
    wave_archive: int | None = None,
    index: int | None = None,
    encoding: AudioEncoding = DEFAULT_ENCODING,
    groups: list[int] | None = None,
) -> JSON:
    """Create a wave sound and assign its files to the selected groups."""
    found = ctx.editable(ctx.archive(archive))
    settings = ctx.new_sound_settings(WaveSound, values)
    for made in ("file", "index"):
        settings.pop(made, None)

    waves = None if wave_archive is None else ctx.item(wave_archive, WaveArchive)
    sound = found.sounds.add_wave(
        settings.pop("name", None),
        path,
        player=settings.pop("player", None),
        groups=[ctx.item(group, Group) for group in groups or []],
        wave_archive=waves,
        index=index,
        loop=encoding.loop,
        sample_format=encoding.sample_format,
        quality=encoding.quality,
        settings=settings,
    )
    return ctx.described(sound)


def new_stream_sound(
    ctx: Context,
    archive: int,
    values: JSON,
    path: str | None = None,
    stream_path: str | None = None,
    index: int | None = None,
    encoding: AudioEncoding = DEFAULT_ENCODING,
) -> JSON:
    """Create a stream sound from audio or an existing native stream.

    Args:
        path: Audio input. None uses the native stream already at stream_path.
        stream_path: Destination for newly encoded audio or the existing native stream path.
    """
    found = ctx.editable(ctx.archive(archive))
    settings = ctx.new_sound_settings(StreamSound, values)
    settings.pop("file", None)

    if path is None:
        new_file, existing = None, stream_path
    else:
        new_file, existing = stream_path, None

    sound = found.sounds.add_stream(
        settings.pop("name", None),
        path,
        player=settings.pop("player", None),
        file=existing,
        path=new_file,
        index=index,
        loop=encoding.loop,
        sample_format=encoding.sample_format,
        quality=encoding.quality,
        settings=settings,
    )
    return ctx.described(sound)


def new_sequence_sound(
    ctx: Context,
    archive: int,
    values: JSON,
    mml: str | None = None,
    midi: str | None = None,
    file: str | None = None,
    start: str | None = None,
    index: int | None = None,
) -> JSON:
    """Create a sequence sound from MML or an input file.

    Args:
        start: Entry label. None uses the first label.
    """
    found = ctx.editable(ctx.archive(archive))
    settings = ctx.new_sound_settings(SequenceSound, values)
    settings.pop("file", None)
    sound = found.sounds.add_sequence(
        settings.pop("name", None),
        player=settings.pop("player", None),
        banks=settings.pop("banks", ()),
        mml=mml,
        midi=midi,
        file=file,
        start=start,
        index=index,
        settings=settings,
    )
    return ctx.described(sound)


def entry(ctx: Context, sound: int) -> JSON:
    return ctx.item(sound, WaveSound).entry.settings()


def set_entry(ctx: Context, sound: int, values: JSON) -> JSON:
    found = ctx.item(sound, WaveSound)
    if not isinstance(values, dict):
        raise ArgumentError(f"expected a settings object, got {values!r}")

    ctx.editable(found.archive)
    found.entry.edit(**values)
    return found.entry.settings()


def change_kind(
    ctx: Context, sound: int, kind: str, groups: list[int] | None = None, remove_unused: bool = False
) -> JSON:
    """Replace a sound with another kind and return its new handle.

    Args:
        groups: Destination group handles. None reuses the original sound's file groups.
    """
    found = ctx.item(sound, Sound)
    new_kind = _kind(kind)
    ctx.editable(found.archive)
    stored_in = None
    if groups is not None:
        stored_in = [ctx.item(group, Group) for group in groups]

    new = found.change_kind(new_kind, groups=stored_in, remove_unused=remove_unused)
    return ctx.described(new)


def _kind(name: str) -> type[Sound[Any]]:
    kind = KINDS.get(name)
    if kind is None:
        raise ArgumentError(f"expected sound kind sequence or wave or stream, got {name!r}")

    return kind


def export_item(
    ctx: Context,
    item: int,
    path: str,
    tracks: list[int] | None = None,
    variation: JSON = None,
    quality: Quality = Quality.CONSOLE,
    sample_format: SampleFormat | None = None,
) -> JSON:
    found = ctx.item(item, Item)
    if isinstance(found, Bank):
        return [str(each) for each in found.export(path)]

    if not isinstance(found, Sound):
        raise ArgumentError(f"handle {item!r} must refer to a sound or instrument bank")

    written = found.export(
        path,
        tracks=tracks,
        variation=variation_of(found.archive, variation),
        quality=quality,
        sample_format=sample_format,
    )
    return [str(each) for each in written]


def copy_into(ctx: Context, items: list[int], archive: int, group: int | None = None) -> JSON:
    target = ctx.editable(ctx.archive(archive))
    if not items:
        return []

    found = [ctx.item(item, Item) for item in items]
    groups = [] if group is None else [ctx.item(group, Group)]
    copies = target.copy(found, groups=groups)
    return [ctx.reference(copy) for copy in copies]


def paste_sound(
    ctx: Context,
    sound: int,
    archive: int,
    player: int | None = None,
    groups: list[int] | None = None,
    index: int | None = None,
    fidelity: Fidelity = Fidelity.SEMANTIC,
    kind: str | None = None,
    stream_tracks: list[list[int]] | None = None,
) -> JSON:
    """Copy a sound into the destination archive.

    Args:
        player: Destination player handle. None uses the suggested player.
        fidelity: Preserve sequence semantics or rendered output.
        kind: Destination sound kind. None retains the source kind.
        stream_tracks: Sequence track groups for a rendered stream.

    Returns:
        The new sound reference and notes about conversion differences.
    """
    found = ctx.item(sound, Sound)
    target = ctx.editable(ctx.archive(archive))
    chosen = None if player is None else ctx.item(player, Player)
    stored_in = [ctx.item(group, Group) for group in groups or []]
    pasted = target.paste(
        found,
        player=chosen,
        groups=stored_in,
        index=index,
        fidelity=fidelity,
        kind=None if kind is None else _kind(kind),
        stream_tracks=stream_tracks,
    )
    return {"sound": ctx.described(pasted.sound), "notes": pasted.notes}


def suggested_player(ctx: Context, archive: int, sound: int) -> JSON:
    """Choose a destination player for the source sound. Return None if the destination has no players."""
    player = ctx.item(sound, Sound).suggested_player(ctx.archive(archive))
    return None if player is None else ctx.reference(player)


def suggested_groups(ctx: Context, player: int) -> JSON:
    found = ctx.item(player, Player)
    return [ctx.reference(group) for group in found.suggested_groups()]
