"""Render archive sounds and standalone audio for file export.

wav_file() returns a complete WAV file. write_sound_wav() streams a rendered archive sound into a seekable file.
exported_audio() supplies 16-bit samples for other encoders. Standalone audio keeps its stored sample rate and loop.

Quality.CONSOLE renders at the console's rate. Archive streams keep their own sample rate then. Unpitched streams also
retain their exact loop length. Quality.BEST renders the way playback does and resamples the floating-point mix to
BEST_RATE. Its WAV files keep the floating-point samples, scaled down evenly where they would clip. Its 16-bit
conversions are dithered.

WAV files of streams can keep their channels apart (ExportOptions.multichannel). Those channels skip the console's mixer
and are resampled straight from the stream's rate. They play at the levels the archive gives the sound and its tracks.
"""

import io
import math
import time
from array import array
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass
from typing import BinaryIO

from pysar_core.codec import pcm
from pysar_core.codec.audio import Audio, FloatArray, SampleArray
from pysar_core.codec.resampling import fitted_loop, resampled_floats
from pysar_core.errors import PysarCoreError
from pysar_core.filesystem import StrPath
from pysar_core.formats import markers
from pysar_core.formats.wav import WavWriter, write_wav
from pysar_core.model import SoundArchive, sources
from pysar_core.model.external_files import ExternalFiles
from pysar_core.model.families import played_value, sound_system
from pysar_core.model.items import Sound, StreamSound
from pysar_core.model.loose_files import LooseFile
from pysar_core.model.sources import SoundSelector, find_sound
from pysar_core.model.stream_regions import regions_of
from pysar_core.playback.options import Variation
from pysar_core.playback.playing import render
from pysar_core.playback.renderers import renderer_for
from pysar_core.playback.timing import duration
from pysar_core.playback.tracks import track_mask
from pysar_core.quality import BEST_RATE, Quality
from pysar_core.rendering import CHANNELS, Renderer, Rendering
from pysar_core.rendering.audio import PIECE_FRAMES
from pysar_core.rendering.engine import FLOAT_SIZE, to_pcm16
from pysar_core.sequence.commands import FULL_VOLUME
from pysar_core.sounds.stream_regions import region_labels
from pysar_core.sounds.timing import Duration

MAX_FADE_SECONDS = 60.0
FRAME_SIZE = CHANNELS * FLOAT_SIZE
# Quality.BEST scales a mix down to this peak
FULL_SCALE = 1.0
# Samples per piece of a finished Quality.BEST mix
BEST_PIECE_SAMPLES = 1 << 16
# Frames rendered past a stream's loop end for the resampler. Its filter reads about 32 frames ahead.
RESAMPLER_REACH = 256
REPORT_SECONDS = 0.1
# Release tails can render past the expected length. The share stays below 1 until the file is written.
MOST_SHARE = 0.99
# Signed 16-bit samples per full scale
SAMPLE_SCALE = 1 << 15

Report = Callable[[float], None]


@dataclass(frozen=True, slots=True)
class ExportOptions:
    """Select rendering options for an export.

    Args:
        loops: Additional passes through an archive sound's loop.
        directory: External-file lookup override. None uses the archive's search paths.
        tracks: Track indexes to retain. None keeps every track.
        fade: Seconds of fade-out after the last loop pass of a looping sound. A faded file has no loop.
        progress: Receives the share of an archive sound rendered so far, from 0 to below 1, ten times a second at
            most. Sounds of unknown length report nothing.
        multichannel: WAV files of streams keep each of their channels instead of the stereo mix. Applies to streams
            of more than two channels, and to any stream with tracks picked. Channels follow the order of the tracks.
    """

    loops: int = 0
    directory: ExternalFiles | StrPath | None = None
    tracks: Collection[int] | None = None
    variation: Variation | None = None
    quality: Quality = Quality.CONSOLE
    fade: float = 0.0
    progress: Report | None = None
    multichannel: bool = False

    def __post_init__(self) -> None:
        if self.loops < 0:
            raise ValueError(f"loop count must be nonnegative, got {self.loops!r}")
        if not 0 <= self.fade <= MAX_FADE_SECONDS:
            raise ValueError(f"fade must be 0-{MAX_FADE_SECONDS:g} seconds, got {self.fade!r}")


@dataclass(frozen=True, slots=True)
class _Rendered:
    pieces: Iterator[bytes]
    sample_rate: int
    # Sequence loop markers become available after rendering finishes.
    rendering: Rendering | None = None
    known_loop: tuple[int, int] | None = None
    channels: int = CHANNELS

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
    rendered = _render_sound(archive, name, options, apart=options.multichannel)
    as_floats = options.quality is Quality.BEST
    start = file.tell()
    writer = WavWriter(file, rendered.channels, rendered.sample_rate, floats=as_floats)
    for piece in rendered.pieces:
        if as_floats:
            writer.write_floats(_floats(piece))
        else:
            writer.write(to_pcm16(piece))

    writer.finish(rendered.loop)
    sound = find_sound(archive, name)
    if isinstance(sound, StreamSound):
        _write_regions(file, start, archive, sound, rendered.sample_rate)


def _write_regions(file: BinaryIO, start: int, archive: SoundArchive, sound: StreamSound, sample_rate: int) -> None:
    """Mark a stream's regions with cue points, at the times they play in the rendered audio."""
    regions = regions_of(archive, sound)
    if not regions:
        return

    rate = sample_rate / played_value(archive, sound, "pitch")
    ranges = [(round(each.start_seconds * rate), round(each.end_seconds * rate)) for each in regions]
    markers.append_wav_chunks(file, markers.wav_marker_chunks(ranges, region_labels(regions)), start=start)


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


def _render_sound(
    archive: SoundArchive, name: SoundSelector | None, options: ExportOptions, *, apart: bool = False
) -> _Rendered:
    sound = find_sound(archive, name)
    if isinstance(sound, StreamSound):
        stored = _stored_channels(archive, sound, options) if apart else None
        if stored is not None:
            return stored

        if options.quality is Quality.BEST:
            return _best_stream(archive, sound, options)

        return _render_stream(archive, sound, options)

    timed = _timed(archive, sound, options)
    renderer = renderer_for(
        archive, sound, directory=options.directory, tracks=options.tracks, variation=options.variation, timed=timed
    )
    rendered = _render_to_end(renderer, options, _counting(options, _expected_frames(timed, options, renderer)))
    if options.quality is Quality.BEST:
        return _at_best_rate(rendered)

    return rendered


def _timed(archive: SoundArchive, sound: Sound, options: ExportOptions) -> Duration | None:
    """Time a sound for progress reports. The renderer reuses the timing instead of simulating ahead itself."""
    if options.progress is None:
        return None

    try:
        return duration(archive, sound, directory=options.directory, variation=options.variation)
    except PysarCoreError:
        return None


def _expected_frames(timed: Duration | None, options: ExportOptions, renderer: Renderer) -> int | None:
    if timed is None or timed.seconds is None:
        return None

    seconds = timed.seconds
    if timed.loop is not None:
        start, end = timed.loop
        # A fade-out renders a whole extra pass (_faded_to_end())
        passes = options.loops + (1 if options.fade > 0 else 0)
        seconds += passes * (end - start)

    return round(seconds * renderer.system.output_rate)


_Count = Callable[[Iterator[bytes]], Iterator[bytes]]


def _counting(options: ExportOptions, frames: int | None) -> _Count:
    """Return what reports the rendered pieces passing through it as a share of frames."""
    report = options.progress
    if report is None or not frames:
        return lambda pieces: pieces

    return lambda pieces: _counted(pieces, report, frames)


def _counted(pieces: Iterator[bytes], report: Report, frames: int) -> Iterator[bytes]:
    rendered = 0
    reported = -math.inf
    for piece in pieces:
        rendered += len(piece) // FRAME_SIZE
        now = time.monotonic()
        if now - reported >= REPORT_SECONDS:
            reported = now
            report(min(rendered / frames, MOST_SHARE))

        yield piece


def _at_best_rate(rendered: _Rendered) -> _Rendered:
    samples = array("f")
    for piece in rendered.pieces:
        samples.frombytes(piece)

    samples, loop = resampled_floats(samples, CHANNELS, rendered.sample_rate, BEST_RATE, rendered.loop)
    return _best_mix(samples, loop)


def _best_mix(samples: FloatArray, loop: tuple[int, int] | None) -> _Rendered:
    samples = pcm.limited_floats(samples, FULL_SCALE)
    return _Rendered(_float_pieces(samples), BEST_RATE, known_loop=loop)


def _float_pieces(samples: FloatArray) -> Iterator[bytes]:
    with memoryview(samples) as view:
        for start in range(0, len(view), BEST_PIECE_SAMPLES):
            yield view[start : start + BEST_PIECE_SAMPLES].tobytes()


def _render_to_end(renderer: Renderer, options: ExportOptions, count: _Count) -> _Rendered:
    if options.fade > 0:
        return _faded_to_end(renderer, options, count)

    rendering = Rendering(renderer, loops=options.loops, unhurried=True)
    rate = renderer.system.output_rate
    return _Rendered(count(rendering.raw()), rate, rendering)


def _faded_to_end(renderer: Renderer, options: ExportOptions, count: _Count) -> _Rendered:
    # One more pass plays on under the fade. Where the last pass starts is known only once it ends.
    rendering = Rendering(renderer, loops=options.loops + 1, unhurried=True)
    samples = array("f")
    for piece in count(rendering.raw()):
        samples.frombytes(piece)

    rate = renderer.system.output_rate
    if rendering.repeated is None:
        return _Rendered(iter([samples.tobytes()]), rate, known_loop=rendering.loop)

    start = rendering.repeated[0]
    length = round(options.fade * rate)
    del samples[(start + length) * CHANNELS :]
    _fade_out(samples, start * CHANNELS, 0, length)
    return _Rendered(iter([samples.tobytes()]), rate)


def _render_stream(archive: SoundArchive, sound: StreamSound, options: ExportOptions) -> _Rendered:
    timing = sources.stream_timing(archive, sound, options.directory)
    system = sound_system(archive).best_at(timing.sample_rate)
    renderer = renderer_for(
        archive, sound, directory=options.directory, tracks=options.tracks, variation=options.variation, system=system
    )
    if played_value(archive, sound, "pitch") != 1.0:
        timed = _timed(archive, sound, options)
        return _render_to_end(renderer, options, _counting(options, _expected_frames(timed, options, renderer)))

    count, loop = _looped_length(timing.sample_count, timing.loop, options.loops)
    if loop is not None and options.fade > 0:
        return _faded_stream(renderer, count, options)

    pieces = _counting(options, count)(_sample_pieces(renderer, count))
    return _Rendered(pieces, system.output_rate, known_loop=loop)


def _best_stream(archive: SoundArchive, sound: StreamSound, options: ExportOptions) -> _Rendered:
    # Playback renders streams at the console's rate like the rest. One stream sample lasts scale samples there.
    timing = sources.stream_timing(archive, sound, options.directory)
    renderer = renderer_for(
        archive, sound, directory=options.directory, tracks=options.tracks, variation=options.variation
    )
    rate = renderer.system.output_rate
    scale = renderer.system.sample_rate / (timing.sample_rate * played_value(archive, sound, "pitch"))
    count, loop = _looped_length(timing.sample_count, timing.loop, options.loops)
    if loop is not None and options.fade > 0:
        return _at_best_rate(_faded_stream(renderer, round(count * scale), options))

    if loop is None:
        frames = round(count * scale)
        return _at_best_rate(_Rendered(_counting(options, frames)(_sample_pieces(renderer, frames)), rate))

    # The loop seldom lasts a whole number of samples at either rate. Resampling stretches it a little to one at
    # BEST_RATE. What renders past its end is the loop again. The resampler reads into it.
    start, end = loop[0] * scale, loop[1] * scale
    frames = math.ceil(end) + RESAMPLER_REACH
    samples = array("f")
    for piece in _counting(options, frames)(_sample_pieces(renderer, frames)):
        samples.frombytes(piece)

    stretched, _, best_loop = fitted_loop((start, end), rate, BEST_RATE)
    samples, _ = resampled_floats(samples, CHANNELS, rate, stretched)
    del samples[best_loop[1] * CHANNELS :]
    return _best_mix(samples, best_loop)


def _stored_channels(archive: SoundArchive, sound: StreamSound, options: ExportOptions) -> _Rendered | None:
    """Render a stream's channels apart for ExportOptions.multichannel. None if it mixes to stereo instead.

    Takes every track up to as many as the console plays, also those the sound leaves off. A channel plays at the
    sound's volume times its first track's.
    """
    tracks = sources.stream_tracks(archive, sound, options.directory)[: sound_system(archive).stream_tracks]
    picked = list(range(len(tracks)))
    if options.tracks is not None:
        mask = track_mask(tracks, options.tracks)
        picked = [number for number in picked if mask >> number & 1]

    volume = played_value(archive, sound, "volume") / FULL_VOLUME
    loaded = sound.channel_count or None
    gains: dict[int, float] = {}
    for number in picked:
        for index in tracks[number].channels:
            if loaded is None or index < loaded:
                gains.setdefault(index, volume * tracks[number].volume / FULL_VOLUME)

    if options.tracks is None and len(gains) <= CHANNELS:
        return None

    audio = sources.stream_of(archive, sound, options.directory).audio
    gains = {index: gain for index, gain in gains.items() if index < audio.channel_count}
    if not gains:
        return None

    rate = audio.sample_rate * played_value(archive, sound, "pitch")
    count, loop = _looped_length(audio.sample_count, audio.loop, options.loops)
    length = count
    if loop is not None and options.fade > 0:
        length += round(options.fade * rate)
        loop = None

    best = options.quality is Quality.BEST
    kept_loop = loop
    columns = []
    for place, (index, gain) in enumerate(gains.items()):
        samples = array("f", map((gain / SAMPLE_SCALE).__mul__, _looped(audio.channels[index], audio.loop, length)))
        if length > count:
            _fade_out(samples, count, 0, length - count, 1)

        if best:
            samples, kept_loop = resampled_floats(samples, 1, rate, BEST_RATE, loop)

        columns.append(samples)
        if options.progress is not None:
            options.progress(MOST_SHARE * (place + 1) / len(gains))

    sample_rate = BEST_RATE if best else round(rate)
    return _Rendered(_float_pieces(_interleaved(columns)), sample_rate, known_loop=kept_loop, channels=len(columns))


def _looped(samples: SampleArray, loop: tuple[int, int] | None, length: int) -> SampleArray:
    """Play samples through their loop until there are length of them."""
    if loop is None:
        return samples[:length]

    start, end = loop
    looped = samples[:end]
    while len(looped) < length:
        looped += samples[start:end]

    del looped[length:]
    return looped


def _interleaved(columns: list[FloatArray]) -> FloatArray:
    if len(columns) == 1:
        return columns[0]

    frames = array("f", bytes(FLOAT_SIZE * len(columns) * len(columns[0])))
    for place, column in enumerate(columns):
        frames[place :: len(columns)] = column

    return frames


def _faded_stream(renderer: Renderer, count: int, options: ExportOptions) -> _Rendered:
    rate = renderer.system.output_rate
    fade = round(options.fade * rate)
    pieces = _counting(options, count + fade)(_sample_pieces(renderer, count + fade))
    return _Rendered(_faded(pieces, count, fade), rate)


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


def _faded(pieces: Iterator[bytes], start: int, length: int) -> Iterator[bytes]:
    position = 0
    for piece in pieces:
        count = len(piece) // (CHANNELS * FLOAT_SIZE)
        if position + count <= start:
            yield piece
        else:
            samples = _floats(piece)
            first = max(0, start - position)
            _fade_out(samples, first * CHANNELS, max(0, position - start), length)
            yield samples.tobytes()

        position += count


def _fade_out(samples: FloatArray, first: int, position: int, length: int, channels: int = CHANNELS) -> None:
    """Scale interleaved samples from index first along a linear fade.

    Args:
        position: Frames of the fade already past at first.
        length: Frames of the whole fade.
    """
    for index in range(first, len(samples)):
        samples[index] *= max(0.0, 1.0 - (position + (index - first) // channels) / length)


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
