"""Expose sound playback and background exports through JSON-RPC.

Streaming clients read base64-encoded signed 16-bit PCM in little-endian stereo order. Speaker playback uses previews.
Long exports and duration scans run as jobs that keep their source archives busy.
"""

import base64
import sys
import threading
from array import array
from typing import Any

from pysar_core.exporting.dump import Progress
from pysar_core.handles import SequenceSound, Sound, StreamSound
from pysar_core.host.context import Context
from pysar_core.host.sequence_methods import variation_of
from pysar_core.host.values import JSON
from pysar_core.playback.previews import Preview
from pysar_core.quality import Quality
from pysar_core.rendering import Playback

SAMPLE_ORDER = "little"


def sound_duration(ctx: Context, sound: int) -> JSON:
    found = ctx.item(sound, Sound)
    return ctx.json(found.duration(), found.archive)


def play(
    ctx: Context, sound: int, position: float = 0.0, tracks: list[int] | None = None, variation: JSON = None
) -> JSON:
    """Start speaker playback and return its numeric reference.

    Args:
        position: Start time in seconds.
        tracks: Stream or sequence track numbers. None selects every track.
    """
    found = ctx.item(sound, Sound)
    preview = _preview(found, tracks, variation)
    return ctx.play(preview, found.archive, position)


def stream(
    ctx: Context, sound: int, position: float = 0.0, tracks: list[int] | None = None, variation: JSON = None
) -> JSON:
    """Prepare playback for client-side audio output and return its handle plus PCM format."""
    found = ctx.item(sound, Sound)
    preview = _preview(found, tracks, variation)
    handle = ctx.keep(preview, found.archive, position)
    return {"playing": handle, "sample_rate": preview.sample_rate, "channels": 2}


def read(ctx: Context, playing: int, count: int) -> JSON:
    """Read count frames of interleaved stereo PCM.

    Unrendered preview frames return silence without blocking. Finished sounds can return fewer frames.
    """
    sound = ctx.handles.find(playing, object)
    if isinstance(sound, Playback):
        samples = sound.read(count)
        return {"samples": _encoded(samples), "finished": sound.finished}

    preview = ctx.handles.find(playing, Preview)
    samples = preview.read_now(count)
    return {"samples": _encoded(samples), **playback_state(ctx, playing)}


def stream_tracks(ctx: Context, sound: int) -> JSON:
    found = ctx.item(sound, StreamSound)
    return ctx.json(found.stream_tracks(), found.archive)


def stream_regions(ctx: Context, sound: int) -> JSON:
    found = ctx.item(sound, StreamSound)
    return ctx.json(found.regions(), found.archive)


def set_stream_regions(ctx: Context, sound: int, regions: list[list[int]]) -> JSON:
    """Replace a stream's regions with [start, end] sample pairs as one edit. Returns them as stored."""
    found = ctx.item(sound, StreamSound)
    return ctx.json(found.set_regions([(start, end) for start, end in regions]), found.archive)


def sequence_tracks(ctx: Context, sound: int) -> JSON:
    """Return the sequence track numbers accepted by playback track selection."""
    found = ctx.item(sound, SequenceSound)
    return found.track_numbers()


def export_tracks(
    ctx: Context, sound: int, folder: str, extension: str = ".wav", quality: Quality = Quality.CONSOLE
) -> JSON:
    found = ctx.item(sound, Sound)
    written = found.export_tracks(folder, extension=extension, quality=quality)
    return [str(path) for path in written]


def stop(ctx: Context, playing: int) -> JSON:
    """Release playback and remove its reference. Bank notes may continue through their release."""
    state: JSON = {}
    if isinstance(ctx.handles.find(playing, object), Preview):
        state = playback_state(ctx, playing)

    ctx.forget_sound(playing)
    return {**state, "playing": False}


def seek(ctx: Context, playing: int, position: float) -> JSON:
    ctx.handles.find(playing, Preview).seek(position)
    return playback_state(ctx, playing)


def playback_state(ctx: Context, playing: int) -> JSON:
    """Report playback position and held note keys by sequence track."""
    preview = ctx.handles.find(playing, Preview)
    sound = ctx.playing.get(playing)
    keys = {str(track): held for track, held in preview.keys.items()}
    return {
        "position": preview.position,
        "rendered": preview.rendered_seconds,
        "length": preview.length,
        "playing": sound is not None and sound.playing,
        "finished": preview.finished,
        "keys": keys,
    }


def prerender(ctx: Context, archive: int, sounds: list[int]) -> JSON:
    found = ctx.archive(archive)
    found.prerender([ctx.item(sound, Sound) for sound in sounds])
    return None


def dump_job(
    ctx: Context, archive: int, folder: str, converted: bool = False, quality: Quality = Quality.CONSOLE
) -> JSON:
    found = ctx.archive(archive)

    def work(progress: Progress, cancel: threading.Event) -> JSON:
        report = found.dump(folder, converted=converted, progress=progress, cancel=cancel, quality=quality)
        return ctx.json(report, found)

    return {"job": ctx.jobs.start(work, [found.model])}


def export_sounds_job(
    ctx: Context, archive: int, sounds: list[int], folder: str, quality: Quality = Quality.CONSOLE
) -> JSON:
    found = ctx.archive(archive)
    picked = [ctx.item(sound, Sound) for sound in sounds]

    def work(progress: Progress, cancel: threading.Event) -> JSON:
        report = found.export_sounds(picked, folder, progress=progress, cancel=cancel, quality=quality)
        return ctx.json(report, found)

    return {"job": ctx.jobs.start(work, [found.model])}


def durations_job(ctx: Context, archive: int, sounds: list[int]) -> JSON:
    """Calculate durations in a background job. Unplayable sounds return None."""
    found = ctx.archive(archive)
    picked = [ctx.item(sound, Sound) for sound in sounds]

    def work(progress: Progress, cancel: threading.Event) -> JSON:
        durations = found.durations(picked, progress=progress, cancel=cancel)
        return [ctx.json(each, found) for each in durations]

    return {"job": ctx.jobs.start(work, [found.model])}


def cancel_job(ctx: Context, job: int) -> JSON:
    ctx.jobs.cancel(job)
    return None


def _preview(sound: Sound[Any], tracks: list[int] | None, variation: JSON) -> Preview:
    way = variation_of(sound.archive, variation)
    return sound.preview(tracks=tracks, variation=way)


def _encoded(samples: "array[int]") -> str:
    if sys.byteorder != SAMPLE_ORDER:
        samples = array("h", samples)
        samples.byteswap()

    return base64.b64encode(samples.tobytes()).decode("ascii")
