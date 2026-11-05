"""Adapt archive and workspace operations to JSON-RPC.

These methods resolve numeric handles through Context before calling the public archive API.
Catalog responses include inspector data. Revision and job checks protect edits made through the host.
"""

from pathlib import Path
from typing import Any

from pysar_core.errors import ArgumentError
from pysar_core.formats.support import Target
from pysar_core.handles import Archive, Group, Handle, Item, LoadFlag, Sound, SoundSet
from pysar_core.host.context import ITEM_LISTS, Context
from pysar_core.host.values import JSON, REFERENCED
from pysar_core.platform import Family, Platform


def open_archive(ctx: Context, path: str) -> JSON:
    return ctx.summary(ctx.archive_handle(ctx.workspace.open(path)))


def new_archive(ctx: Context, platform: Platform, family: Family | None = None) -> JSON:

    target = Target.newest(platform, family)
    return ctx.summary(ctx.archive_handle(ctx.workspace.new(target)))


def close_archive(ctx: Context, archive: int, discard: bool = False) -> JSON:
    found = ctx.editable(ctx.archive(archive))
    ctx.workspace.close(found.model, discard=discard)
    ctx.stop_sounds(found)
    ctx.handles.forget(found.model)
    ctx.forget_archive(found.model)
    return None


def archives(ctx: Context) -> JSON:
    return [ctx.summary(ctx.archive_handle(each)) for each in ctx.workspace.archives]


def save(ctx: Context, archive: int, path: str | None = None) -> JSON:
    found = ctx.archive(archive)
    ctx.workspace.save(found.model, path)
    return ctx.summary(found)


def save_all(ctx: Context) -> JSON:
    report = ctx.workspace.save_all()
    return {
        "saved": [ctx.summary(ctx.archive_handle(each)) for each in report.saved],
        "failed": [{"archive": ctx.handles.number(each), "error": error} for each, error in report.failed],
    }


def set_game_folder(ctx: Context, path: str | None) -> JSON:
    ctx.set_game_folder(None if path is None else Path(path))
    return None


def set_safe_mode(ctx: Context, archive: int, on: bool) -> JSON:
    found = ctx.archive(archive)
    found.safe_mode = on
    return ctx.summary(found)


def set_names_left_out(ctx: Context, archive: int, left_out: bool) -> JSON:
    """Set name-table serialization for formats that support unnamed items."""
    found = ctx.editable(ctx.archive(archive))
    found.names_left_out = left_out
    return ctx.summary(found)


def items(ctx: Context, archive: int, kind: str) -> JSON:
    found = ctx.archive(archive)
    return [ctx.reference(item, index) for index, item in enumerate(_list(found, kind))]


def catalog(ctx: Context, archive: int, kind: str) -> JSON:
    """Return item settings and usage counts for the archive inspector."""
    found = ctx.archive(archive)
    return [
        {**ctx.reference(item, index), "settings": ctx.settings(item), **_inspected(ctx, item)}
        for index, item in enumerate(_list(found, kind))
    ]


def validate_archive(ctx: Context, archive: int) -> JSON:
    found = ctx.archive(archive)
    return [
        {"severity": problem.severity.value, "message": problem.message, "item": _subject(ctx, problem.item, found)}
        for problem in found.problems()
    ]


def undo(ctx: Context, archive: int) -> JSON:
    found = ctx.editable(ctx.archive(archive))
    found.undo()
    return ctx.summary(found)


def redo(ctx: Context, archive: int) -> JSON:
    found = ctx.editable(ctx.archive(archive))
    found.redo()
    return ctx.summary(found)


def player_limits(ctx: Context, archive: int) -> JSON:
    found = ctx.archive(archive)
    return ctx.json(found.limits, found)


def set_player_limits(ctx: Context, archive: int, values: JSON) -> JSON:
    found = ctx.editable(ctx.archive(archive))
    found.limits.edit(**ctx.settings_from(found.limits, values))
    return ctx.json(found.limits, found)


def missing_files(ctx: Context, archive: int) -> JSON:
    return ctx.archive(archive).missing_files()


def pick_file(ctx: Context, archive: int, stored_path: str, path: str) -> JSON:
    """Use a selected disk file to resolve an external archive path."""
    ctx.archive(archive).pick(stored_path, path)
    return missing_files(ctx, archive)


def get_item(ctx: Context, item: int) -> JSON:
    return ctx.described(ctx.item(item, Handle))


def set_item(ctx: Context, item: int, values: JSON) -> JSON:
    found = ctx.item(item, Handle)
    ctx.editable(found.archive)
    found.edit(**ctx.settings_from(found, values))
    return get_item(ctx, item)


def add_item(ctx: Context, archive: int, kind: str, values: JSON, index: int | None = None) -> JSON:
    found = ctx.editable(ctx.archive(archive))
    new, listed = ctx.new_item(kind, values)
    return ctx.described(_list(found, listed).add_item(new, index=index))


def remove_item(ctx: Context, item: int) -> JSON:
    found = ctx.item(item, Item)
    ctx.editable(found.archive)
    found.remove()
    return None


def move_item(ctx: Context, item: int, index: int) -> JSON:
    found = ctx.item(item, Item)
    ctx.editable(found.archive)
    found.move(index)
    return ctx.reference(found)


def duplicate_sound(ctx: Context, sound: int, name: str | None = None) -> JSON:
    found = ctx.item(sound, Sound)
    ctx.editable(found.archive)
    return ctx.described(found.duplicate(name))


def users(ctx: Context, item: int) -> JSON:
    found = ctx.item(item, Item)
    return [ctx.json(user, found.archive) for user in found.users]


def add_to_group(ctx: Context, group: int, file: int, index: int | None = None) -> JSON:
    found = ctx.item(group, Group)
    ctx.editable(found.archive)
    found.add_file(ctx.item(file, Item), index)
    return get_item(ctx, group)


def remove_from_group(ctx: Context, group: int, file: int) -> JSON:
    found = ctx.item(group, Group)
    ctx.editable(found.archive)
    found.remove_file(ctx.item(file, Item))
    return get_item(ctx, group)


def load(ctx: Context, group: int, item: int, parts: LoadFlag = LoadFlag.ALL) -> JSON:
    """Add group load flags for an item."""
    found = ctx.item(group, Group)
    ctx.editable(found.archive)
    found.load(ctx.item(item, Item), parts)
    return get_item(ctx, group)


def unload(ctx: Context, group: int, item: int) -> JSON:
    """Remove group load flags and dependencies used only by that item."""
    found = ctx.item(group, Group)
    ctx.editable(found.archive)
    found.unload(ctx.item(item, Item))
    return get_item(ctx, group)


def add_to_set(ctx: Context, sound_set: int, sound: int) -> JSON:
    found = ctx.item(sound_set, SoundSet)
    ctx.editable(found.archive)
    found.add_sound(ctx.item(sound, Sound))
    return get_item(ctx, sound_set)


def remove_from_set(ctx: Context, sound_set: int, sound: int) -> JSON:
    found = ctx.item(sound_set, SoundSet)
    ctx.editable(found.archive)
    found.remove_sound(ctx.item(sound, Sound))
    return get_item(ctx, sound_set)


def _list(archive: Archive, kind: str) -> Any:
    if kind not in ITEM_LISTS:
        raise ArgumentError(f"unknown archive item list {kind!r}. Expected {' or '.join(ITEM_LISTS)}")

    return getattr(archive, kind)


def _inspected(ctx: Context, item: Item[Any]) -> dict[str, Any]:
    """Describe item usage without rebuilding indexes for each item.

    The model caches its archive-wide reverse index.
    """
    shown: dict[str, Any] = {"users": len(item.users)}
    if isinstance(item, Sound):
        file = item.file
        shown["groups"] = [ctx.reference(group) for group in item.groups]
        shown["sets"] = [ctx.reference(each) for each in item.sound_sets]
        shown["file_size"] = None if file is None or file.is_external else file.size

    return shown


def _subject(ctx: Context, subject: object, archive: Archive) -> JSON:
    if subject is None:
        return None

    if isinstance(subject, REFERENCED):
        return ctx.json(subject, archive)

    name = getattr(subject, "name", None)
    kind = type(subject).__name__
    return f"{kind} {name!r}" if name else kind
