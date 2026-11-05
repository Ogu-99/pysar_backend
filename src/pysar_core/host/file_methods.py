"""Expose standalone stream and wave files through JSON-RPC.

file.open registers a public File handle outside the archive workspace. Playback and exports use the stored track order.
Closing the file stops its speaker playback and invalidates its references.
"""

from pysar_core.convert.encoding import SampleFormat
from pysar_core.errors import UnsupportedError
from pysar_core.formats.kinds import FileKind
from pysar_core.handles import File, open
from pysar_core.host.context import Context
from pysar_core.host.values import JSON, to_json
from pysar_core.quality import Quality

PLAYABLE = (FileKind.STREAM, FileKind.WAVE)


def open_file(ctx: Context, path: str) -> JSON:
    opened = open(path)
    if not isinstance(opened, File) or opened.kind not in PLAYABLE:
        raise UnsupportedError(f"file {path!r} is not a stream or wave. Open archives with workspace.open")

    return {"file": ctx.handles.number(opened), **_describe(ctx, opened)}


def describe(ctx: Context, file: int) -> JSON:
    return _describe(ctx, ctx.handles.find(file, File))


def play(ctx: Context, file: int, position: float = 0.0, tracks: list[int] | None = None) -> JSON:
    """Start speaker playback at position in seconds and return its reference."""
    found = ctx.handles.find(file, File)
    return ctx.play(found.preview(tracks=tracks), found, position)


def stream(ctx: Context, file: int, position: float = 0.0, tracks: list[int] | None = None) -> JSON:
    """Prepare a standalone file for client-side PCM playback."""
    found = ctx.handles.find(file, File)
    preview = found.preview(tracks=tracks)
    handle = ctx.keep(preview, found, position)
    return {"playing": handle, "sample_rate": preview.sample_rate, "channels": 2}


def export_file(
    ctx: Context,
    file: int,
    path: str,
    tracks: list[int] | None = None,
    sample_format: SampleFormat | None = None,
    quality: Quality = Quality.CONSOLE,
) -> JSON:
    """Export the file using the destination suffix and selected encoding."""
    found = ctx.handles.find(file, File)
    written = found.export(path, tracks=tracks, quality=quality, sample_format=sample_format)
    return [str(each) for each in written]


def export_file_tracks(ctx: Context, file: int, folder: str, extension: str = ".wav") -> JSON:
    found = ctx.handles.find(file, File)
    written = found.export_tracks(folder, extension=extension)
    return [str(path) for path in written]


def close(ctx: Context, file: int) -> JSON:
    found = ctx.handles.find(file, File)
    ctx.stop_sounds(found)
    ctx.handles.forget(found)
    return None


def _describe(ctx: Context, file: File) -> JSON:
    """Read file timing and track metadata without decoding its samples."""
    timing = file.timing()
    rate = timing.sample_rate
    loop = None
    if timing.loop is not None:
        loop = [sample / rate for sample in timing.loop]

    return {
        "magic": file.magic,
        "platform": file.platform.value,
        "family": file.family.value,
        "path": None if file.path is None else str(file.path),
        "sample_rate": rate,
        "length": timing.sample_count / rate,
        "loop": loop,
        "tracks": to_json(file.stream_tracks(), ctx.handles),
    }
