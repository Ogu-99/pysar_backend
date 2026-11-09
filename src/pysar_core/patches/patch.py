"""Turn an archive's changes into a patch without game data, and read and write patch files.

make_patch() keeps the changes that can apply to other archives as Operations, which name the items they change.
Added sounds travel in a small archive of their own with the players, banks and files the editor added for them.
Changed original files become deltas that only apply to the same original data. The rest comes back as LeftOut.

A patch file is a zip archive of patch.json, the added sounds' archive, their external files and the deltas.
"""

import enum
import io
import json
import zipfile
import zlib
from collections.abc import Iterator
from dataclasses import dataclass, field, fields, is_dataclass
from typing import Any

import zstandard

from pysar_core.errors import FormatError
from pysar_core.filesystem import StrPath, save_file
from pysar_core.formats import deltas
from pysar_core.model.archive import SoundArchive
from pysar_core.model.files import MAGIC_SIZE, StoredFile
from pysar_core.model.items import LIST_NAMES, Group, Player, Sound
from pysar_core.model.transfer import copy_items
from pysar_core.patches.changes import (
    NAMED_LISTS,
    Changes,
    FileChange,
    ItemChange,
    compare,
    file_data,
    file_paths,
    settings_of,
)
from pysar_core.platform import Family, Platform

FORMAT = 1
LEVEL = 3
# A file that keeps less than this share of its original was replaced, like a stream with new audio. Its data is the
# editor's own, so it travels whole and applies to any file of the same format. Deltas match whole blocks, so a small
# file shares nothing with its original even when only a little changed.
REPLACED_SHARE = 20
REPLACED_SIZE = 0x10000
# Settings that only mean the same thing with the same file, like the index of a wave sound in its file
FILE_BOUND = frozenset({"index", "start_offset", "start_position", "channel_count", "tracks", "track_flags", "loop"})


class Action(enum.StrEnum):
    ADD = "add"
    SET = "set"
    DATA = "data"
    REMOVE = "remove"
    RENAME = "rename"


@dataclass(frozen=True, slots=True)
class Operation:
    """One change to the item of a kind and name, by its list name and its name in the original archive.

    details depend on the action:

    - add: a sound's position in the patch's content and the names of its player and groups, or a player's settings
    - set: settings as JSON, and for settings bound to the item's file that file's size and CRC-32
    - data: the owners that lead to the file and the delta's position in deltas. A delta from an edited file has the
      original's size and CRC-32. A replaced file's has no original and the format's magic as hex instead.
    - rename: the new name
    """

    action: Action
    kind: str
    name: str | None
    details: dict[str, Any] = field(default_factory=dict)


class Reason(enum.StrEnum):
    GAME_DATA = "game data"
    """An added sound needs files of the game, like an original bank."""
    KIND = "kind"
    """The item's playback kind changed."""
    OTHER_FILE = "other file"
    """The item refers to another file now."""
    GROUP = "group"
    """The group's original entries changed."""
    ADDED = "added"
    """The editor added an item that isn't a sound or player."""
    UNNAMED = "unnamed"
    """Nothing names the item or an item its settings refer to."""


@dataclass(frozen=True, slots=True)
class LeftOut:
    """A change a patch can't carry. name is the edited item's name."""

    kind: str
    name: str | None
    reason: Reason


@dataclass(slots=True)
class Patch:
    """Operations in the order they apply, with the data they need.

    Args:
        content: Archive with the added sounds. Empty if none were added.
        external: Data of the content's external files by stored path.
    """

    name: str
    family: Family
    platform: Platform
    operations: list[Operation]
    content: bytes = b""
    external: dict[str, bytes] = field(default_factory=dict)
    deltas: list[bytes] = field(default_factory=list)


def make_patch(
    base: SoundArchive, edited: SoundArchive, name: str, *, game_data: bool = False
) -> tuple[Patch, list[LeftOut]]:
    """Make a patch of what edited changed compared with base, the archive it was opened from.

    Args:
        game_data: Let added sounds take the game's files along. Only for a patch that isn't shared, like one that
            undoes a change by going from the edited archive back to an earlier one.

    Returns:
        The patch and the changes it leaves out.
    """
    return _Making(base, edited, compare(base, edited), name, game_data).patch()


class _Unnamed(Exception):
    pass


class _Making:
    def __init__(self, base: SoundArchive, edited: SoundArchive, changes: Changes, name: str, game_data: bool) -> None:
        self.base = base
        self.edited = edited
        self.changes = changes
        self.game_data = game_data
        self.lists = {item: kind for kind in NAMED_LISTS for item in getattr(edited, kind)}
        self.base_lists = {item: kind for kind in NAMED_LISTS for item in getattr(base, kind)}
        self.left_out: list[LeftOut] = []
        self.result = Patch(name, edited.family, edited.platform, [])

    def patch(self) -> tuple[Patch, list[LeftOut]]:
        players, sets, removals, renames, sounds = [], [], [], [], []
        for change in self.changes.items:
            if change.base is None:
                kind = self.lists[change.edited]
                if isinstance(change.edited, Player):
                    players.append(change)
                elif isinstance(change.edited, Sound):
                    sounds.append(change.edited)
                else:
                    self._leave_out(kind, change.edited, Reason.ADDED)
            elif change.edited is None:
                removals.append(change.base)
            else:
                sets.append(change)
                if change.renamed:
                    renames.append(change)

        operations = self.result.operations
        operations += [op for change in players if (op := self._added_player(change.edited))]
        for change in sets:
            operations += self._settings(change)

        operations += [op for change in self.changes.files if (op := self._data(change))]
        operations += [Operation(Action.REMOVE, self._base_kind(item), item.name) for item in removals if item.name]
        operations += [
            Operation(Action.RENAME, self._base_kind(change.base), change.base.name, {"to": change.edited.name})
            for change in renames
            if change.base.name is not None
        ]
        operations += self._added_sounds(sounds)
        if self.changes.limits:
            operations.append(
                Operation(Action.SET, "limits", None, {"settings": _encoded(self.edited.limits, self._name_of)})
            )

        return self.result, self.left_out

    def _settings(self, change: ItemChange) -> Iterator[Operation]:
        kind = self._base_kind(change.base)
        if change.kind_changed:
            self._leave_out(kind, change.edited, Reason.KIND)
            return

        settings = [name for name in change.settings if name in _plain_settings(type(change.edited))]
        if len(settings) < len(change.settings):
            reason = Reason.GROUP if isinstance(change.edited, Group) else Reason.OTHER_FILE
            self._leave_out(kind, change.edited, reason)

        if not settings or change.base.name is None:
            return

        try:
            values = {name: _encoded(getattr(change.edited, name), self._name_of) for name in settings}
        except _Unnamed:
            self._leave_out(kind, change.edited, Reason.UNNAMED)
            return

        free = {name: value for name, value in values.items() if name not in FILE_BOUND}
        bound = {name: value for name, value in values.items() if name in FILE_BOUND}
        if free:
            yield Operation(Action.SET, kind, change.base.name, {"settings": free})

        if bound:
            file = change.base.file
            guard = {"size": file.size, "crc": zlib.crc32(file.data)} if file is not None else None
            yield Operation(Action.SET, kind, change.base.name, {"settings": bound, "file": guard})

    def _data(self, change: FileChange) -> Operation | None:
        if not change.owners:
            self.left_out.append(LeftOut("files", None, Reason.UNNAMED))
            return None

        original = file_data(self.base, change.base) or b""
        data = file_data(self.edited, change.edited) or b""
        kind, name, _ = change.owners[0]
        details: dict[str, Any] = {"owners": [[kind, name, list(path)] for kind, name, path in change.owners]}
        delta = deltas.encode(original, data)
        if len(data) >= REPLACED_SIZE and deltas.copied(delta) * REPLACED_SHARE < len(data):
            delta = deltas.encode(b"", data)
            details["magic"] = data[:MAGIC_SIZE].hex()
        else:
            details |= {"size": len(original), "crc": zlib.crc32(original)}

        self.result.deltas.append(delta)
        details["delta"] = len(self.result.deltas) - 1
        return Operation(Action.DATA, kind, name, details)

    def _added_player(self, player: Player) -> Operation | None:
        if player.name is None:
            self._leave_out("players", player, Reason.UNNAMED)
            return None

        settings = {
            each.name: _encoded(getattr(player, each.name), self._name_of)
            for each in fields(player)
            if each.name != "name"
        }
        return Operation(Action.ADD, "players", player.name, {"settings": settings})

    def _added_sounds(self, sounds: list[Sound]) -> list[Operation]:
        portable = []
        for sound in sounds:
            if sound.name is None:
                self._leave_out("sounds", sound, Reason.UNNAMED)
            elif not self.game_data and not all(self.edited.provenance.added(file) for file in _resources(sound)):
                self._leave_out("sounds", sound, Reason.GAME_DATA)
            else:
                portable.append(sound)

        if not portable:
            return []

        content = SoundArchive(self.edited.target)
        copy_items(self.edited, portable, content)
        self.result.content = content.to_bytes()
        self.result.external = {
            file.external_path: file.data
            for file in content.files
            if file.external_path is not None and not file.is_empty
        }
        operations = []
        for index, sound in enumerate(portable):
            details = {
                "content": index,
                "player": sound.player.name if sound.player is not None else None,
                "groups": [group.name for group in self._groups_of(sound) if group.name is not None],
            }
            operations.append(Operation(Action.ADD, "sounds", sound.name, details))

        return operations

    def _groups_of(self, sound: Sound) -> list[Group]:
        files = {file for _, file in file_paths(sound)}
        return [group for group in self.edited.groups if any(entry.file in files for entry in group.items)]

    def _name_of(self, item: object) -> str:
        original = self.changes.matches.get(item, item)
        name: str | None = getattr(original, "name", None)
        if name is None:
            raise _Unnamed
        return name

    def _base_kind(self, item: object) -> str:
        return self.base_lists[item]

    def _leave_out(self, kind: str, item: Any, reason: Reason) -> None:
        self.left_out.append(LeftOut(kind, item.name, reason))


def _resources(sound: Sound) -> Iterator[StoredFile]:
    """List the files a sound needs, those of its banks included."""
    yield from (file for _, file in file_paths(sound))
    for bank in getattr(sound, "banks", ()):
        if bank is not None:
            yield from (file for _, file in file_paths(bank))


def _plain_settings(kind: type) -> set[str]:
    """Name the settings a patch carries. Group entries refer to files."""
    return set(settings_of(kind)) - {"items", "loads"}


def _encoded(value: Any, name_of: Any) -> Any:
    """Turn a setting into JSON with items as their names."""
    if value is None or isinstance(value, bool | str):
        return value

    if isinstance(value, enum.Enum):
        return value.value

    if isinstance(value, int | float):
        return value

    if isinstance(value, tuple(LIST_NAMES)):
        return {"name": name_of(value)}

    if isinstance(value, list | tuple):
        return [_encoded(each, name_of) for each in value]

    if is_dataclass(value) and not isinstance(value, type):
        return {each.name: _encoded(getattr(value, each.name), name_of) for each in fields(value)}

    raise TypeError(f"cannot encode setting of type {type(value).__name__!r}")


def write_patch(patch: Patch, path: StrPath) -> None:
    save_file(path, patch_bytes(patch))


def patch_bytes(patch: Patch) -> bytes:
    manifest = {
        "format": FORMAT,
        "name": patch.name,
        "family": patch.family.value,
        "platform": patch.platform.value,
        "operations": [
            {"action": op.action.value, "kind": op.kind, "name": op.name, **op.details} for op in patch.operations
        ],
        "external": sorted(patch.external),
    }
    compressor = zstandard.ZstdCompressor(level=LEVEL)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as written:
        written.writestr("patch.json", json.dumps(manifest, ensure_ascii=False, indent=1), zipfile.ZIP_DEFLATED)
        if patch.content:
            written.writestr("content.zst", compressor.compress(patch.content))
        for index, stored_path in enumerate(sorted(patch.external)):
            written.writestr(f"external/{index}.zst", compressor.compress(patch.external[stored_path]))
        for index, delta in enumerate(patch.deltas):
            written.writestr(f"deltas/{index}", delta)

    return buffer.getvalue()


def read_patch(path: StrPath) -> Patch:
    """Read a patch file.

    Raises:
        FormatError: If the file isn't a patch, is damaged or needs a newer pysar_core.
    """
    with open(path, "rb") as file:
        return patch_from_bytes(file.read())


def patch_from_bytes(data: bytes) -> Patch:
    """Read a patch from the bytes of a patch file.

    Raises:
        FormatError: If data isn't a patch, is damaged or needs a newer pysar_core.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as read:
            names = set(read.namelist())
            manifest = json.loads(read.read("patch.json"))
            if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
                found = manifest.get("format") if isinstance(manifest, dict) else None
                raise FormatError(f"unsupported patch format {found!r}, expected {FORMAT}")

            decompressor = zstandard.ZstdDecompressor()
            content = decompressor.decompress(read.read("content.zst")) if "content.zst" in names else b""
            external = {
                stored_path: decompressor.decompress(read.read(f"external/{index}.zst"))
                for index, stored_path in enumerate(manifest["external"])
            }
            count = sum(1 for name in names if name.startswith("deltas/"))
            patch_deltas = [read.read(f"deltas/{index}") for index in range(count)]
            operations = [_operation(entry) for entry in manifest["operations"]]
            return Patch(
                manifest["name"],
                Family(manifest["family"]),
                Platform(manifest["platform"]),
                operations,
                content,
                external,
                patch_deltas,
            )
    except (zipfile.BadZipFile, KeyError, TypeError, ValueError, zstandard.ZstdError) as error:
        raise FormatError(f"cannot read patch of {len(data)} bytes: {error}") from error


def _operation(entry: dict[str, Any]) -> Operation:
    details = {key: value for key, value in entry.items() if key not in ("action", "kind", "name")}
    return Operation(Action(entry["action"]), entry["kind"], entry["name"], details)
