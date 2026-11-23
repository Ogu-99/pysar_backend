"""Render audio or prepare it for live playback.

render() collects samples in memory. render_to_wav() writes an archive sound as it renders. prepare() returns a
controllable playback object and play() sends it to the configured speaker backend. Standalone files retain their
stored sample rate when decoded by render(). Archive sounds use their console's rendering settings.
"""

from collections.abc import Collection
from typing import BinaryIO

from pysar_core.codec.audio import Audio
from pysar_core.errors import UnsupportedError
from pysar_core.filesystem import StrPath
from pysar_core.formats.wav import WavWriter
from pysar_core.model import SoundArchive
from pysar_core.model.external_files import ExternalFiles
from pysar_core.model.sources import SoundSelector, find_sound
from pysar_core.opening import Source, opened
from pysar_core.playback import speakers
from pysar_core.playback.options import Variation
from pysar_core.playback.renderers import renderer_for, source_renderer
from pysar_core.playback.sources import stream_of
from pysar_core.playback.speakers import PlayingSound
from pysar_core.playback.tracks import track_audio
from pysar_core.rendering import CHANNELS, Playback, render_to_end
from pysar_core.rendering.audio import DEFAULT_MAX_SECONDS, DEFAULT_TAIL_SECONDS, Rendering


def render(
    source: Source | Audio,
    name: SoundSelector | None = None,
    *,
    loops: int = 0,
    max_seconds: float = DEFAULT_MAX_SECONDS,
    tail_seconds: float = DEFAULT_TAIL_SECONDS,
    directory: ExternalFiles | StrPath | None = None,
    tracks: Collection[int] | None = None,
    variation: Variation | None = None,
    part: tuple[int, int] | None = None,
) -> Audio:
    """Collect rendered audio or decode a standalone file.

    Standalone streams and waves keep their stored sample rate and loop. Their duration ignores the rendering limits.

    Args:
        name: Archive sound selector or wave-archive index. None is valid for a standalone stream or wave.
        loops: Additional loop passes for archive sounds.
        max_seconds: Rendering limit for archive sounds.
        tail_seconds: Time allowed for archive sounds to decay after playback stops.
        directory: External-file lookup override. None uses the archive's search paths.
        tracks: Track indexes to retain. None keeps every track.
        part: An archive stream sound's (start, end) samples to render alone (renderers.renderer_for()).
    """
    opened_source = opened(source)
    if not isinstance(opened_source, SoundArchive):
        if variation is not None:
            raise UnsupportedError("variations require an archive sequence sound")

        if part is not None:
            raise UnsupportedError("parts require an archive stream sound")

        stream = stream_of(opened_source, name)
        return stream.audio if tracks is None else track_audio(stream, tracks)

    renderer = renderer_for(
        opened_source,
        find_sound(opened_source, name),
        directory=directory,
        tracks=tracks,
        variation=variation,
        part=part,
    )
    return render_to_end(renderer, loops=loops, max_seconds=max_seconds, tail_seconds=tail_seconds)


def render_to_wav(
    archive: SoundArchive,
    sound: SoundSelector,
    file: BinaryIO,
    *,
    loops: int = 0,
    max_seconds: float = DEFAULT_MAX_SECONDS,
    tail_seconds: float = DEFAULT_TAIL_SECONDS,
    directory: ExternalFiles | StrPath | None = None,
    tracks: Collection[int] | None = None,
    variation: Variation | None = None,
) -> None:
    """Stream rendered samples into a seekable WAV destination.

    The output matches write_wav(render(...)) without keeping the complete audio in memory. Playback options and
    duration limits follow render().
    """
    renderer = renderer_for(archive, sound, directory=directory, tracks=tracks, variation=variation)
    rendering = Rendering(
        renderer, loops=loops, max_seconds=max_seconds, tail_seconds=tail_seconds, unhurried=True
    )
    writer = WavWriter(file, CHANNELS, renderer.system.output_rate)
    for piece in rendering:
        writer.write(piece)

    writer.finish(rendering.loop)


def play(
    source: Source | Audio,
    name: SoundSelector | None = None,
    *,
    loops: int | None = 0,
    max_seconds: float | None = None,
    tail_seconds: float = DEFAULT_TAIL_SECONDS,
    directory: ExternalFiles | StrPath | None = None,
    tracks: Collection[int] | None = None,
    variation: Variation | None = None,
) -> PlayingSound:
    """Start speaker playback and return its controller.

    The sounddevice backend plays while rendering. Other backends render the complete clip before launching a system
    player. Playback keeps the program alive until the sound ends or is stopped.

    Args:
        loops: Additional loop passes. None repeats until stopped or limited by max_seconds.
        max_seconds: Playback limit. None uses DEFAULT_MAX_SECONDS when the speaker backend cannot stream.
        tail_seconds: Time allowed for notes to decay after playback stops.
    """
    if max_seconds is None and not speakers.can_stream():
        max_seconds = DEFAULT_MAX_SECONDS

    playback = prepare(
        source,
        name,
        loops=loops,
        max_seconds=max_seconds,
        tail_seconds=tail_seconds,
        directory=directory,
        tracks=tracks,
        variation=variation,
    )
    return speakers.play(playback)


def prepare(
    source: Source | Audio,
    name: SoundSelector | None = None,
    *,
    loops: int | None = None,
    max_seconds: float | None = None,
    tail_seconds: float = DEFAULT_TAIL_SECONDS,
    directory: ExternalFiles | StrPath | None = None,
    tracks: Collection[int] | None = None,
    variation: Variation | None = None,
) -> Playback:
    """Create playback state for an application to drive and stop.

    Source selection and rendering settings follow render(). This function does not start speaker output.

    Args:
        loops: Additional loop passes. None leaves repetition under the application's control.
        max_seconds: Playback limit. None imposes no time limit.
        tail_seconds: Time allowed for notes to decay after playback stops.
    """
    renderer = source_renderer(source, name, directory=directory, tracks=tracks, variation=variation)
    return Playback(renderer, loops=loops, max_seconds=max_seconds, tail_seconds=tail_seconds)
