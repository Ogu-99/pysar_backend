"""Keep the workspace and resources used by host methods.

Context resolves numeric references to public handles. It also owns playback controllers and background jobs.
Closing an archive removes its numeric references. Archive wrappers share the workspace's previews and search folder.
"""

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

from pysar_core.errors import ArgumentError, EditError, UnsupportedError
from pysar_core.handles import Archive, Handle, Sound
from pysar_core.handles.wrapping import unwrap, wrap
from pysar_core.host.handles import Handles
from pysar_core.host.jobs import Jobs
from pysar_core.host.values import reference, settings_from_json, settings_to_json, to_json
from pysar_core.model import SoundArchive, StoredFile
from pysar_core.model import items as model_items
from pysar_core.playback import speakers as speakers
from pysar_core.playback.previews import Preview
from pysar_core.playback.speakers import PlayingSound
from pysar_core.rendering import Playback
from pysar_core.workspace import Workspace

H = TypeVar("H")


NEW_ITEMS: dict[str, tuple[type, str]] = {
    kind.__name__: (kind, model_items.list_name(kind))
    for kind in (
        model_items.Player,
        model_items.Bank,
        model_items.Group,
        model_items.SoundSet,
        model_items.SequenceSound,
        model_items.WaveSound,
        model_items.StreamSound,
    )
}


ITEM_LISTS = tuple(model_items.LIST_NAMES.values())


@dataclass(slots=True)
class Context:
    """Own one server's workspace and runtime resources."""

    workspace: Workspace
    handles: Handles
    jobs: Jobs

    playing: dict[int, PlayingSound] = field(default_factory=dict)

    archives: dict[SoundArchive, Archive] = field(default_factory=dict)

    def archive(self, handle: object) -> Archive:
        return self.archive_handle(self.handles.find(handle, SoundArchive))

    def archive_handle(self, model: SoundArchive) -> Archive:
        """Reuse the archive wrapper bound to the workspace's previews and search folder."""
        archive = self.archives.get(model)
        if archive is None:
            archive = self.archives[model] = Archive(model, self.workspace.previews)
            if self.workspace.game_folder is not None:
                archive.look_in(self.workspace.game_folder)

        return archive

    def forget_archive(self, model: SoundArchive) -> None:
        self.archives.pop(model, None)

    def set_game_folder(self, folder: Path | None) -> None:
        old = self.workspace.game_folder
        for archive in self.archives.values():
            if old is not None:
                archive.stop_looking_in(old)

            if folder is not None:
                archive.look_in(folder)

        self.workspace.game_folder = folder

    def item(self, handle: object, kind: type[H]) -> H:
        found = self.handles.find(handle, object)
        owner = self.handles.owner(handle) if isinstance(handle, int) else None
        if not isinstance(owner, SoundArchive):
            raise ArgumentError(f"handle {handle!r} does not belong to an archive")

        item = wrap(self.archive_handle(owner), found)
        if not isinstance(item, kind):
            raise ArgumentError(f"handle {handle!r} refers to {type(item).__name__}, expected {kind.__name__}")

        return item

    def settings_from(self, handle: Handle, values: Any) -> dict[str, Any]:
        return settings_from_json(values, type(unwrap(handle)), self.handles)

    def new_sound_settings(self, kind: type[Sound[Any]], values: Any) -> dict[str, Any]:
        return settings_from_json(values, kind.kind, self.handles)

    def new_item(self, kind: str, values: Any) -> tuple[Any, str]:
        found = NEW_ITEMS.get(kind)
        if found is None:
            raise ArgumentError(f"item kind {kind!r} cannot be created from settings")

        item_type, items = found
        return item_type(**settings_from_json(values, item_type, self.handles)), items

    def editable(self, archive: Archive) -> Archive:
        self.jobs.check_free(archive.model)
        return archive

    def json(self, value: Any, archive: Archive) -> Any:
        return to_json(value, self.handles, archive.model)

    def settings(self, item: Handle) -> Any:
        """Serialize editable settings or stored-file metadata."""
        target = unwrap(item)
        if isinstance(target, StoredFile):
            return {
                "name": getattr(target, "name", None),
                "magic": target.magic,
                "size": target.size,
                "external_path": target.external_path,
            }

        return settings_to_json(target, self.handles, item.archive.model)

    def described(self, item: Handle) -> dict[str, Any]:
        return {**self.reference(item), "settings": self.settings(item)}

    def reference(self, item: Handle, index: int | None = None) -> dict[str, Any]:
        """Return a stable reference with its archive-list position.

        Args:
            index: Known position. None searches by object identity.
        """
        model = item.archive.model
        target = unwrap(item)
        found = reference(target, self.handles, model)
        if index is None:
            items = model.list_of(target)
            index = next((at for at, each in enumerate(items) if each is target), None)

        found["index"] = index
        return found

    def play(self, sound: Preview | Playback, owner: object, position: float) -> Any:
        """Start speaker playback and return its numeric reference.

        Args:
            position: Preview start time in seconds. Playback objects retain their current position.
        """
        if not speakers.can_stream():
            if sys.platform == "linux":
                raise UnsupportedError(
                    "preview playback requires sounddevice and PortAudio. Install PortAudio with your package manager "
                    "(Debian/Ubuntu: sudo apt install libportaudio2)"
                )
            raise UnsupportedError("preview playback requires sounddevice and a working PortAudio installation")

        handle = self.keep(sound, owner, position)
        try:
            self.playing[handle] = speakers.play(sound)
        except BaseException:
            # An output that fails to open would leave the handle and its
            # audio registered for good.
            self.forget_sound(handle)
            raise

        return {"playing": handle}

    def keep(self, sound: Preview | Playback, owner: object, position: float) -> int:
        """Retain playback state and discard completed speaker playback handles."""
        for handle, playing in list(self.playing.items()):
            if not playing.playing:
                self.forget_sound(handle)

        if isinstance(sound, Preview):
            sound.seek(position)

        return self.handles.number(sound, _model_of(owner))

    def forget_sound(self, handle: int) -> None:
        """Stop speaker playback and remove the numeric reference. Notes may fade through their release."""
        sound = self.playing.pop(handle, None)
        if sound is not None:
            sound.stop()

        self.handles.forget(self.handles.find(handle, object))

    def stop_sounds(self, owner: object) -> None:
        model = _model_of(owner)
        for handle in list(self.playing):
            if self.handles.owner(handle) is model:
                self.forget_sound(handle)

    def close(self) -> None:
        """Release runtime resources after jobs finish. Workspace archives remain open."""
        for handle in list(self.playing):
            self.forget_sound(handle)

        self.jobs.close()
        self.handles.clear()
        self.archives.clear()
        self.workspace.previews.clear()

    def check_revision(self, archive: Archive, revision: int | None) -> None:
        """Reject stale edits before changing the archive.

        Args:
            revision: Required history revision. None disables the check.
        """
        now = archive.history.revision
        if revision is not None and revision != now:
            raise EditError(f"archive changed since revision {revision!r}, current revision is {now!r}")

    def summary(self, archive: Archive) -> dict[str, Any]:
        """Describe the archive state needed by the editor."""
        model, history = archive.model, archive.history
        return {
            "handle": self.handles.number(model),
            "path": None if archive.path is None else str(archive.path),
            "opened_from": _opened_from(archive),
            "platform": archive.platform.value,
            "family": archive.family.value,
            "version": str(archive.version),
            "unsaved": self.workspace.is_unsaved(model),
            "safe_mode": archive.safe_mode,
            "names_left_out": archive.names_left_out,
            "undo": history.undo_description,
            "redo": history.redo_description,
            "revision": history.revision,
            "counts": {name: len(getattr(model, name)) for name in ITEM_LISTS},
        }


def _opened_from(archive: Archive) -> dict[str, str] | None:
    inside = archive.opened_from
    if inside is None:
        return None

    return {"container": str(inside.container), "name": inside.name}


def _model_of(owner: object) -> object:
    return owner.model if isinstance(owner, Archive) else owner
