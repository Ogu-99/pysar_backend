"""Render archive sounds and standalone audio for file export.

wav_file() returns a complete WAV file. write_sound_wav() streams a rendered archive sound into a seekable file.
exported_audio() supplies 16-bit samples for other encoders. Quality.BEST uses floating-point WAV samples and dithers
16-bit conversions. Standalone audio keeps its stored sample rate and loop.

Archive streams preserve their sample rate. Unpitched streams also retain their exact loop length.
"""

import io
import math
from array import array
from collections.abc import Collection, Iterator
from dataclasses import dataclass
from typing import BinaryIO

from pysar_core.codec import pcm
from pysar_core.codec.audio import Audio, FloatArray
from pysar_core.filesystem import StrPath
from pysar_core.formats.wav import WavWriter, write_wav
from pysar_core.model import SoundArchive, sources
from pysar_core.model.external_files import ExternalFiles
from pysar_core.model.families import played_value, sound_system
from pysar_core.model.items import StreamSound
from pysar_core.model.loose_files import LooseFile
from pysar_core.model.sources import SoundSelector, find_sound
from pysar_core.playback.options import Variation
from pysar_core.playback.playing import render
from pysar_core.playback.renderers import renderer_for
from pysar_core.quality import BEST_RATE, Quality
from pysar_core.rendering import CHANNELS, Renderer, Rendering
from pysar_core.rendering.audio import PIECE_FRAMES
from pysar_core.rendering.engine import FLOAT_SIZE, to_pcm16


@dataclass(frozen=True, slots=True)
class ExportOptions:
    """Select rendering options for an export.

    Args:
        loops: Additional passes through an archive sound's loop.
        directory: External-file lookup override. None uses the archive's search paths.
        tracks: Track indexes to retain. None keeps every track.
    """

    loops: int = 0
    directory: ExternalFiles | StrPath | None = None
    tracks: Collection[int] | None = None
    variation: Variation | None = None
    quality: Quality = Quality.CONSOLE

    def __post_init__(self) -> None:
        if self.loops < 0:
            raise ValueError(f"loop count must be nonnegative, got {self.loops!r}")


@dataclass(frozen=True, slots=True)
class _Rendered:
    pieces: Iterator[bytes]
    sample_rate: int
    # Sequence loop markers become available after rendering finishes.
    rendering: Rendering | None = None
    known_loop: tuple[int, int] | None = None

    @property
    def loop(self) -> tuple[int, int] | None:
        if self.rendering is not None:
            return self.rendering.loop

        return self.known_loop


def wav_file(opened: SoundArchive | LooseFile, name: SoundSelector | None, options: ExportOptions) -> bytes:
    """Encode selected audio as a complete WAV file."""
    if not isinstance(opened, SoundArchive):
        return write_wav(_loose_audio(opened, name, options))

    file = io.BytesIO()
    write_sound_wav(file, opened, name, options)
    return file.getvalue()


def write_sound_wav(file: BinaryIO, archive: SoundArchive, name: SoundSelector | None, options: ExportOptions) -> None:
    """Write an archive sound to a seekable file without retaining the full audio."""
    rendered = _render_sound(archive, name, options)
    as_floats = options.quality is Quality.BEST
    writer = WavWriter(file, CHANNELS, rendered.sample_rate, floats=as_floats)
    for piece in rendered.pieces:
        if as_floats:
            writer.write_floats(_floats(piece))
        else:
            writer.write(to_pcm16(piece))

    writer.finish(rendered.loop)


def exported_audio(opened: SoundArchive | LooseFile, name: SoundSelector | None, options: ExportOptions) -> Audio:
    """Return selected audio as signed 16-bit samples.

    Quality.BEST adds dither when converting the rendered floating-point samples.
    """
    if not isinstance(opened, SoundArchive):
        return _loose_audio(opened, name, options)

    rendered = _render_sound(opened, name, options)
    data = b"".join(rendered.pieces)
    dither = options.quality is Quality.BEST
    samples = pcm.decode_float(data, FLOAT_SIZE, pcm.NATIVE_ORDER, dither=dither)
    channels = [samples[channel::CHANNELS] for channel in range(CHANNELS)]
    return Audio(channels, rendered.sample_rate, rendered.loop)


def _loose_audio(opened: LooseFile, name: SoundSelector | None, options: ExportOptions) -> Audio:
    return render(opened, name, tracks=options.tracks, variation=options.variation)


def _render_sound(archive: SoundArchive, name: SoundSelector | None, options: ExportOptions) -> _Rendered:
    sound = find_sound(archive, name)
    if isinstance(sound, StreamSound):
        return _render_stream(archive, sound, options)

    system = None
    if options.quality is Quality.BEST:
        system = sound_system(archive).best_at(BEST_RATE)

    renderer = renderer_for(
        archive, sound, directory=options.directory, tracks=options.tracks, variation=options.variation, system=system
    )
    return _render_to_end(renderer, options)


def _render_to_end(renderer: Renderer, options: ExportOptions) -> _Rendered:
    rendering = Rendering(renderer, loops=options.loops)
    rate = renderer.system.output_rate
    return _Rendered(rendering.raw(), rate, rendering)


def _render_stream(archive: SoundArchive, sound: StreamSound, options: ExportOptions) -> _Rendered:
    timing = sources.stream_timing(archive, sound, options.directory)
    system = sound_system(archive).best_at(timing.sample_rate)
    renderer = renderer_for(
        archive, sound, directory=options.directory, tracks=options.tracks, variation=options.variation, system=system
    )
    if played_value(archive, sound, "pitch") != 1.0:
        return _render_to_end(renderer, options)

    count, loop = _looped_length(timing.sample_count, timing.loop, options.loops)
    pieces = _sample_pieces(renderer, count)
    return _Rendered(pieces, system.output_rate, known_loop=loop)


def _sample_pieces(renderer: Renderer, count: int) -> Iterator[bytes]:
    frame_size = renderer.system.frame_samples * CHANNELS * FLOAT_SIZE
    left = count * CHANNELS * FLOAT_SIZE
    while left > 0:
        frames = min(PIECE_FRAMES, math.ceil(left / frame_size))
        piece = renderer.render(frames)[:left]
        if not piece:
            # Silent streams still need their full sample count in the exported file.
            piece = bytes(min(left, frames * frame_size))

        left -= len(piece)
        yield piece


def _looped_length(sample_count: int, loop: tuple[int, int] | None, loops: int) -> tuple[int, tuple[int, int] | None]:
    if loop is None:
        return sample_count, None

    start, end = loop
    count = end + loops * (end - start)
    return count, (count - (end - start), count)


def _floats(piece: bytes) -> FloatArray:
    floats = array("f")
    floats.frombytes(piece)
    return floats
