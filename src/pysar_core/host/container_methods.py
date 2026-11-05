"""Expose container members through JSON-RPC.

Container handles live outside the archive workspace. These methods delegate edits and saving to the public container
API. Closing a container stops its speaker playback and invalidates its references.
"""

from pathlib import Path

from pysar_core.errors import UnsupportedError
from pysar_core.handles import Container, File, open_container
from pysar_core.host.context import Context
from pysar_core.host.values import JSON


def open_file(ctx: Context, path: str) -> JSON:
    container = open_container(path)
    return {"container": ctx.handles.number(container), **_describe(container)}


def files(ctx: Context, container: int) -> JSON:
    return _describe(ctx.handles.find(container, Container))


def extract(ctx: Context, container: int, name: str, path: str) -> JSON:
    found = ctx.handles.find(container, Container)
    found.extract(name, path)
    return path


def replace(ctx: Context, container: int, name: str, path: str) -> JSON:
    found = ctx.handles.find(container, Container)
    found.replace(name, Path(path).read_bytes())
    return _describe(found)


def add(ctx: Context, container: int, name: str, path: str) -> JSON:
    found = ctx.handles.find(container, Container)
    found.add(name, Path(path).read_bytes())
    return _describe(found)


def remove(ctx: Context, container: int, name: str) -> JSON:
    found = ctx.handles.find(container, Container)
    found.remove(name)
    return _describe(found)


def save(ctx: Context, container: int, path: str | None = None) -> JSON:
    found = ctx.handles.find(container, Container)
    found.save(path)
    return _describe(found)


def close(ctx: Context, container: int) -> JSON:
    found = ctx.handles.find(container, Container)
    ctx.stop_sounds(found)
    ctx.handles.forget(found)
    return None


def play(ctx: Context, container: int, name: str, position: float = 0.0, tracks: list[int] | None = None) -> JSON:
    """Start speaker playback of a standalone member at position in seconds."""
    found = ctx.handles.find(container, Container)
    opened = found[name]
    if not isinstance(opened, File):
        raise UnsupportedError(
            f"container member {name!r} cannot play alone. Use container.extract before workspace.open"
        )

    return ctx.play(opened.preview(tracks=tracks), found, position)


def _describe(container: Container) -> JSON:
    path = None if container.path is None else str(container.path)
    files = [{"name": file.name, "magic": file.magic, "size": file.size} for file in container.files]
    compressed = container.compressed is not None
    kind = container.kind.value
    return {"kind": kind, "compressed": compressed, "path": path, "files": files}
