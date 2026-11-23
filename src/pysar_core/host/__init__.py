"""Expose the editor's JSON-RPC methods over standard input and output.

new_server() binds the method registry to a workspace and its resources. main() runs the line-based transport.
Method annotations define JSON argument conversion. Background jobs send progress notifications through the same server.
"""

import inspect
import io
import sys
import typing
from collections.abc import Callable
from functools import partial
from typing import Any, TextIO

from pysar_core.host import (
    archive_methods,
    container_methods,
    content_methods,
    file_methods,
    sequence_methods,
    sound_methods,
)
from pysar_core.host.context import Context
from pysar_core.host.handles import Handles
from pysar_core.host.jobs import Jobs
from pysar_core.host.rpc import Server
from pysar_core.host.values import from_json
from pysar_core.workspace import Workspace

METHODS: dict[str, Callable[..., Any]] = {
    "workspace.open": archive_methods.open_archive,
    "workspace.new": archive_methods.new_archive,
    "workspace.close": archive_methods.close_archive,
    "workspace.archives": archive_methods.archives,
    "workspace.save": archive_methods.save,
    "workspace.save_all": archive_methods.save_all,
    "workspace.set_game_folder": archive_methods.set_game_folder,
    "archive.items": archive_methods.items,
    "archive.catalog": archive_methods.catalog,
    "archive.missing_files": archive_methods.missing_files,
    "archive.pick_file": archive_methods.pick_file,
    "archive.validate": archive_methods.validate_archive,
    "archive.set_safe_mode": archive_methods.set_safe_mode,
    "archive.set_names_left_out": archive_methods.set_names_left_out,
    "archive.undo": archive_methods.undo,
    "archive.redo": archive_methods.redo,
    "archive.player_limits": archive_methods.player_limits,
    "archive.set_player_limits": archive_methods.set_player_limits,
    "archive.copy_into": content_methods.copy_into,
    "archive.suggested_player": content_methods.suggested_player,
    "archive.mml_mistakes": sequence_methods.mml_mistakes,
    "mml.flow": sequence_methods.mml_flow,
    "mml.vocabulary": sequence_methods.mml_vocabulary,
    "item.get": archive_methods.get_item,
    "item.set": archive_methods.set_item,
    "item.add": archive_methods.add_item,
    "item.remove": archive_methods.remove_item,
    "item.move": archive_methods.move_item,
    "item.users": archive_methods.users,
    "item.import": content_methods.import_into,
    "item.export": content_methods.export_item,
    "group.add_file": archive_methods.add_to_group,
    "group.remove_file": archive_methods.remove_from_group,
    "group.load": archive_methods.load,
    "group.unload": archive_methods.unload,
    "set.add_sound": archive_methods.add_to_set,
    "set.remove_sound": archive_methods.remove_from_set,
    "player.suggested_groups": content_methods.suggested_groups,
    "bank.add": content_methods.add_bank,
    "bank.programs": content_methods.programs,
    "bank.set_program": content_methods.set_program,
    "bank.move_program": content_methods.move_program,
    "bank.instrument_wave": content_methods.instrument_wave,
    "bank.add_wave_program": content_methods.add_wave_program,
    "bank.play_note": sequence_methods.play_note,
    "sound.duplicate": archive_methods.duplicate_sound,
    "sound.add_wave_sound": content_methods.new_wave_sound,
    "sound.add_stream_sound": content_methods.new_stream_sound,
    "sound.add_sequence_sound": content_methods.new_sequence_sound,
    "sound.entry": content_methods.entry,
    "sound.set_entry": content_methods.set_entry,
    "sound.change_kind": content_methods.change_kind,
    "sound.paste": content_methods.paste_sound,
    "sound.sequence": sequence_methods.sequence,
    "sound.set_sequence": sequence_methods.set_sequence,
    "sound.set_sequence_start": sequence_methods.set_sequence_start,
    "sound.set_sequence_file": sequence_methods.set_sequence_file,
    "sound.variations": sequence_methods.variations,
    "sound.notes": sequence_methods.notes,
    "sound.duration": sound_methods.sound_duration,
    "sound.stream_tracks": sound_methods.stream_tracks,
    "sound.stream_regions": sound_methods.stream_regions,
    "sound.set_stream_regions": sound_methods.set_stream_regions,
    "sound.sequence_tracks": sound_methods.sequence_tracks,
    "sound.export_tracks": sound_methods.export_tracks,
    "sound.prerender": sound_methods.prerender,
    "playback.play": sound_methods.play,
    "playback.stream": sound_methods.stream,
    "playback.read": sound_methods.read,
    "playback.stop": sound_methods.stop,
    "playback.seek": sound_methods.seek,
    "playback.state": sound_methods.playback_state,
    "job.dump": sound_methods.dump_job,
    "job.export_sounds": sound_methods.export_sounds_job,
    "job.durations": sound_methods.durations_job,
    "job.cancel": sound_methods.cancel_job,
    "container.open": container_methods.open_file,
    "container.files": container_methods.files,
    "container.extract": container_methods.extract,
    "container.replace": container_methods.replace,
    "container.add": container_methods.add,
    "container.remove": container_methods.remove,
    "container.play": container_methods.play,
    "container.save": container_methods.save,
    "container.close": container_methods.close,
    "file.open": file_methods.open_file,
    "file.describe": file_methods.describe,
    "file.play": file_methods.play,
    "file.stream": file_methods.stream,
    "file.export": file_methods.export_file,
    "file.export_tracks": file_methods.export_file_tracks,
    "file.close": file_methods.close,
}


class _HostMethod:
    """Convert named JSON arguments before calling a method with its shared context."""

    def __init__(self, method: Callable[..., Any], context: Context) -> None:
        self._method = method
        self._context = context
        self._hints = typing.get_type_hints(method)
        self.__signature__ = inspect.signature(partial(method, context))

    def __call__(self, **arguments: Any) -> Any:
        handles = self._context.handles
        values = {name: from_json(value, self._hints.get(name, Any), handles) for name, value in arguments.items()}
        return self._method(self._context, **values)


def new_server(output: TextIO, workspace: Workspace | None = None) -> Server:
    """Create a server with independent handle and job registries."""

    server = Server({}, output)
    context = Context(workspace or Workspace(), Handles(), Jobs(server.notify))
    server.methods = {name: _HostMethod(method, context) for name, method in METHODS.items()}
    server.on_close = context.close
    return server


def main() -> None:
    """Serve UTF-8 JSON-RPC messages until standard input closes."""

    for stream in (sys.stdin, sys.stdout):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8")

    server = new_server(sys.stdout)
    try:
        server.serve(sys.stdin)
    finally:
        server.close()
