"""Extract reusable waves or render sounds for kind conversion.

played_wave() describes sounds that can retain one wave and fixed playback settings. rendered() handles other sounds and
chooses loop boundaries after rendering two passes. extent() reports the same boundaries without returning audio.

Track groups render into separate stereo pairs. They share loop boundaries chosen from the complete performance.
"""

import math
from array import array
from collections.abc import Collection, Sequence
from functools import cache
from typing import NamedTuple

from pysar_core.codec import pcm
from pysar_core.codec.audio import Audio, SampleArray
from pysar_core.codec.resampling import resampled
from pysar_core.errors import RenderError
from pysar_core.filesystem import StrPath
from pysar_core.kind_changes import render_loops, single_notes
from pysar_core.kind_changes.panning import sound_panning
from pysar_core.kind_changes.played import PlayedWave, StoredWave
from pysar_core.model import SoundArchive, sources
from pysar_core.model.external_files import ExternalFiles
from pysar_core.model.families import played_value
from pysar_core.model.items import SequenceSound, Sound, StreamSound, WaveSound, describe
from pysar_core.playback.renderers import renderer_for
from pysar_core.rendering import CHANNELS, Renderer, Rendering, WaveSoundRenderer
from pysar_core.rendering.stream import played_tracks
from pysar_core.rendering.systems import SOUND_SYSTEMS, SoundSystem
from pysar_core.sequence.commands import FULL_VOLUME
from pysar_core.sounds import DecodedWaves, WaveSoundData, WaveSoundEntry

PCM16_EXTREMES = (-32768, 32767)


IMPULSE_LEVEL = 0x4000
IMPULSE_OFFSET = 8
MEASURED_FRAMES = 4


TrackGroups = Sequence[Collection[int]]


REFERENCE_VOLUME = 1.0


class _Rendered(NamedTuple):
    samples: SampleArray
    loop: tuple[int, int] | None
    exact: bool
    system: SoundSystem


class Extent(NamedTuple):
    """Rendered duration and loop boundaries after removing resampler delay.

    Loop positions and sample_count count samples per channel at sample_rate.
    """

    loop: tuple[int, int] | None
    sample_count: int
    sample_rate: int


def played_wave(archive: SoundArchive, sound: Sound, directory: ExternalFiles | StrPath | None) -> PlayedWave | None:
    """Extract a reusable wave or return None when playback needs rendering."""
    if isinstance(sound, WaveSound):
        return _wave_sound(archive, sound)

    if isinstance(sound, StreamSound):
        return _stream_sound(archive, sound, directory)

    if isinstance(sound, SequenceSound):
        return single_notes.single_note(archive, sound)

    return None


def rendered(
    archive: SoundArchive,
    sound: Sound,
    directory: ExternalFiles | StrPath | None,
    *,
    volume: float | None = None,
    sample_rate: int | None = None,
    tracks: TrackGroups | None = None,
) -> PlayedWave:
    """Render replacement audio and return the gain needed to preserve sound volume.

    Looping sounds render two passes before choosing a boundary. This lets notes from the intro finish first.
    A short crossfade joins loops whose passes never match.

    Args:
        volume: Positive render-volume multiplier. None uses full volume unless quieter playback prevents clipping.
        sample_rate: Output rate in Hz. None keeps the source hardware rate.
        tracks: Nonempty sequence-track groups. Each group becomes a stereo pair.
    """
    if volume is not None and (not math.isfinite(volume) or volume <= 0):
        raise ValueError(f"render volume must be finite and positive, got {volume!r}")
    if tracks is not None and not tracks:
        raise ValueError(f"expected at least one track group, got {tracks!r}")

    if volume is None:
        volume = 1.0
        audio = _rendered_audio(archive, sound, directory, volume, tracks)
        if 0 < sound.volume < FULL_VOLUME and _clips(audio):
            volume = sound.volume / FULL_VOLUME
            audio = _rendered_audio(archive, sound, directory, volume, tracks)
    else:
        audio = _rendered_audio(archive, sound, directory, volume, tracks)

    if sample_rate is not None:
        audio = resampled(audio, sample_rate)

    return PlayedWave(audio, gain=1 / volume, fx_sends=_fx_sends(archive, sound), rendered=True)


def _wave_sound(archive: SoundArchive, sound: WaveSound) -> PlayedWave | None:
    data = sources.wave_sound_data_of(archive, sound)
    entry = data.entries[sound.index]
    if entry.wave is None:
        return None

    stored = StoredWave(*sources.wave_of(archive, sound))
    return PlayedWave(
        data.waves.audio(entry.wave),
        stored,
        pitch=entry.pitch,
        pan=entry.pan,
        surround_pan=entry.surround_pan,
        envelope=entry.envelope,
        lpf_freq=entry.lpf_freq,
        biquad_type=entry.biquad_type,
        biquad_value=entry.biquad_value,
        main_send=entry.main_send,
        fx_sends=entry.fx_sends,
        panning=sound_panning(archive, sound),
    )


def _stream_sound(
    archive: SoundArchive, sound: StreamSound, directory: ExternalFiles | StrPath | None
) -> PlayedWave | None:
    stream = sources.stream_of(archive, sound, directory)
    system = SOUND_SYSTEMS[archive.family]
    channel_count = sound.channel_count or None
    played = played_tracks(stream, sound.track_flags, channel_count, system)
    if len(played) != 1 or len(played[0][2]) > CHANNELS:
        return None

    _, track, indices = played[0]
    audio = stream.audio
    channels = [audio.channels[index] for index in indices]

    main_send = played_value(archive, sound, "main_send")
    return PlayedWave(
        Audio(channels, audio.sample_rate, audio.loop),
        pitch=played_value(archive, sound, "pitch"),
        gain=track.volume / FULL_VOLUME,
        pan=track.pan,
        lpf_freq=track.lpf_freq,
        biquad_type=track.biquad_type,
        biquad_value=track.biquad_value,
        main_send=max(main_send + track.main_send - FULL_VOLUME, 0),
        fx_sends=tuple(played_value(archive, sound, "fx_sends")),
    )


def _rendered_audio(
    archive: SoundArchive,
    sound: Sound,
    directory: ExternalFiles | StrPath | None,
    volume: float,
    tracks: TrackGroups | None = None,
) -> Audio:
    groups: list[Collection[int] | None] = [None] if tracks is None else list(tracks)
    renders = [_rendering(archive, sound, directory, volume, group) for group in groups]
    loop = renders[0].loop
    if any(render.loop != loop for render in renders):
        raise RenderError(
            f"track groups of {describe(sound)} have different loop boundaries: {[r.loop for r in renders]!r}"
        )

    system = renders[0].system
    pieces = [render.samples for render in renders]
    if loop is not None:
        # Track exports use the full-volume mix as a shared timing reference.
        deciding = renders
        if tracks is not None or volume != REFERENCE_VOLUME:
            whole = _rendering(archive, sound, directory, REFERENCE_VOLUME, None)
            if whole.loop == loop:
                deciding = [whole]

        loop = _seamless(loop, deciding, pieces)

    heard = max(_heard_length(samples) for samples in pieces) // CHANNELS
    loop, length = _cut(loop, heard, system)
    delay = resampling_delay(system)
    for samples in pieces:
        del samples[: delay * CHANNELS]
        del samples[length * CHANNELS :]
        samples.extend([0] * (length * CHANNELS - len(samples)))

    channels = [samples[channel::CHANNELS] for samples in pieces for channel in range(CHANNELS)]
    return Audio(channels, system.output_rate, loop)


def extent(renderer: Renderer) -> Extent:
    """Measure rendered loop boundaries and duration at the renderer's output rate."""
    rendered = _rendered_by(renderer)
    loop = rendered.loop
    if loop is not None:
        loop = _seamless(loop, [rendered], [rendered.samples])

    heard = _heard_length(rendered.samples) // CHANNELS
    system = renderer.system
    loop, sample_count = _cut(loop, heard, system)
    return Extent(loop, sample_count, system.output_rate)


def _rendering(
    archive: SoundArchive,
    sound: Sound,
    directory: ExternalFiles | StrPath | None,
    volume: float,
    tracks: Collection[int] | None,
) -> _Rendered:
    renderer = renderer_for(archive, sound, directory=directory, volume=volume, tracks=tracks)
    return _rendered_by(renderer)


def _rendered_by(renderer: Renderer) -> _Rendered:
    rendering = Rendering(renderer, loops=1, unhurried=True)
    samples = array("h")
    for piece in rendering:
        samples += piece

    exact = rendering.loop is not None
    return _Rendered(samples, rendering.repeated, exact, renderer.system)


def _seamless(loop: tuple[int, int], deciding: list[_Rendered], pieces: list[SampleArray]) -> tuple[int, int]:
    system = deciding[0].system
    rate = system.output_rate
    delay = resampling_delay(system)
    exact = all(render.exact for render in deciding)
    samples = [render.samples for render in deciding]
    moved = render_loops.rotated(samples, loop, rate, exact=exact, first=delay)
    if moved is not None:
        return moved

    for piece in pieces:
        render_loops.crossfaded(piece, loop, rate, first=delay)

    return loop


def _cut(loop: tuple[int, int] | None, heard: int, system: SoundSystem) -> tuple[tuple[int, int] | None, int]:
    delay = resampling_delay(system)
    if loop is None:
        return None, max(heard - delay, system.frame_samples)

    start, end = loop
    return (max(start - delay, 0), end - delay), end - delay


def mixed_down(audio: Audio) -> Audio:
    """Average all channels into one mono channel and preserve timing."""
    return Audio([pcm.mix_down(audio.channels)], audio.sample_rate, audio.loop)


def _heard_length(samples: SampleArray) -> int:

    # Byte scanning avoids a Python loop over every sample in a long silent tail.
    heard_bytes = len(samples.tobytes().rstrip(b"\0"))
    end = -(-heard_bytes // samples.itemsize)

    return end + end % CHANNELS


@cache
def resampling_delay(system: SoundSystem) -> int:
    """Measure native resampler delay in output samples per channel.

    The measurement uses an impulse at the system's output rate.
    """
    samples = system.frame_samples * MEASURED_FRAMES
    click = array("h", bytes(array("h").itemsize * samples))
    click[IMPULSE_OFFSET] = IMPULSE_LEVEL
    audio = Audio([click], system.output_rate)
    data = WaveSoundData([WaveSoundEntry(0)], DecodedWaves([audio]))
    renderer = WaveSoundRenderer(data, 0, system=system)
    output = array("f", renderer.render(MEASURED_FRAMES))
    left = [abs(value) for value in output[::CHANNELS]]
    return left.index(max(left)) - IMPULSE_OFFSET


def _clips(audio: Audio) -> bool:
    return any(_holds(channel, extreme) for channel in audio.channels for extreme in PCM16_EXTREMES)


def _holds(samples: SampleArray, value: int) -> bool:
    # A byte match must start on a sample boundary.
    data = samples.tobytes()
    pattern = array(samples.typecode, [value]).tobytes()
    found = data.find(pattern)
    while found >= 0 and found % samples.itemsize:
        found = data.find(pattern, found + 1)

    return found >= 0


def _fx_sends(archive: SoundArchive, sound: Sound) -> tuple[int, ...]:
    if isinstance(sound, SequenceSound):
        return single_notes.first_note_sends(archive, sound)

    if isinstance(sound, StreamSound):
        return tuple(played_value(archive, sound, "fx_sends"))

    if isinstance(sound, WaveSound):
        played = _wave_sound(archive, sound)
        return () if played is None else played.fx_sends

    return ()
