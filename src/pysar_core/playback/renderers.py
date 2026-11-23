"""Build console renderers from editable archives or standalone audio.

renderer_for() applies archive settings and variation overrides to one sound. source_renderer() also accepts files and
decoded audio. Sequence tracks continue executing when muted. Game-specific layered music can combine multiple
renderers into one output.
"""

from collections.abc import Collection, Sequence
from typing import TYPE_CHECKING

from pysar_core.codec.audio import Audio
from pysar_core.errors import ArgumentError, UnsupportedError
from pysar_core.filesystem import StrPath
from pysar_core.game_audio.jaudio import music as game_music
from pysar_core.game_audio.jaudio.music import MultiParts, multi_parts
from pysar_core.model import SoundArchive, sources
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.external_files import ExternalFiles
from pysar_core.model.families import archive_format, played_value, sound_system
from pysar_core.model.items import SequenceSound, StreamSound, WaveSound, describe
from pysar_core.model.loose_files import LooseFile
from pysar_core.model.sources import SoundSelector, find_sound
from pysar_core.opening import Source, opened
from pysar_core.playback.options import OWN_WAY, Variation, played_settings
from pysar_core.playback.sequences import banks_of, played_code, played_sequence, track_numbers
from pysar_core.playback.sources import stream_of
from pysar_core.playback.tracks import selection_mask, track_mask, track_numbers_from_mask
from pysar_core.rendering import Renderer, SequenceRenderer, StreamRenderer, WaveSoundRenderer
from pysar_core.rendering.mixing import MixRenderer
from pysar_core.rendering.systems import SOUND_SYSTEMS, WII, SoundSystem
from pysar_core.sequence.commands import FULL_VOLUME
from pysar_core.sequence.heard_ahead import Ahead
from pysar_core.sounds.streams import Stream

if TYPE_CHECKING:
    from pysar_core.sounds.timing import Duration


def source_renderer(
    source: Source | Audio,
    name: SoundSelector | None = None,
    *,
    directory: ExternalFiles | StrPath | None = None,
    tracks: Collection[int] | None = None,
    variation: Variation | None = None,
) -> Renderer:
    """Open a source and build its renderer with optional track and variation overrides.

    Raw Audio uses the default Wii sound system. Standalone files use their format family's system.
    """
    opened_source = opened(source)
    if isinstance(opened_source, SoundArchive):
        sound = find_sound(opened_source, name)
        return renderer_for(opened_source, sound, directory=directory, tracks=tracks, variation=variation)

    if variation is not None:
        raise UnsupportedError("variations require an archive sequence sound")

    stream = stream_of(opened_source, name)
    mask = (1 << len(stream.tracks)) - 1
    if tracks is not None:
        mask = track_mask(stream.tracks, tracks)

    system = WII
    if isinstance(opened_source, LooseFile):
        system = SOUND_SYSTEMS[opened_source.family]

    return StreamRenderer(stream, tracks=mask, system=system)


def renderer_for(
    archive: SoundArchive,
    sound: SoundSelector,
    *,
    directory: ExternalFiles | StrPath | None = None,
    volume: float | None = None,
    tracks: Collection[int] | None = None,
    variation: Variation | None = None,
    system: SoundSystem | None = None,
    heard_loop: bool | None = None,
    timed: "Duration | None" = None,
    part: tuple[int, int] | None = None,
) -> Renderer:
    """Build a renderer using a sound's effective archive settings.

    Streams start at sample zero even when the archive stores another start position. Unselected sequence tracks still
    run their control flow.

    Args:
        volume: Replacement gain. 1.0 is full volume. None uses the archive's value.
        directory: External-file lookup override. None uses the archive's search paths.
        system: Replacement sound system. None uses the archive's console.
        heard_loop: False disables audible-loop lookahead when no timing is supplied.
        timed: Known loop timing to reuse instead of recomputing it.
        part: A stream sound's (start, end) samples to play alone, like one of its regions. The part loops over
            itself, so loop passes repeat it.
    """
    sound = sources.find_sound(archive, sound)
    if tracks is not None and not isinstance(sound, StreamSound | SequenceSound):
        raise UnsupportedError(f"track selection requires a stream or sequence sound, got {describe(sound)}")

    if variation is not None and not isinstance(sound, SequenceSound):
        raise UnsupportedError(f"variations require a sequence sound, got {describe(sound)}")

    if part is not None and not isinstance(sound, StreamSound):
        raise UnsupportedError(f"playing a part requires a stream sound, got {describe(sound)}")

    if system is None:
        system = sound_system(archive)

    variation = OWN_WAY if variation is None else variation
    parts = None if part is not None else multi_parts(archive, sound)
    if parts is not None:
        return _multi_renderer(archive, parts, system, volume, directory, tracks, variation)

    if volume is None:
        volume = played_value(archive, sound, "volume") / FULL_VOLUME

    # Some archive versions store fields that their engine ignores. Resolve effective values before rendering.
    pan_mode = played_value(archive, sound, "pan_mode")
    pan_curve = played_value(archive, sound, "pan_curve")
    if isinstance(sound, SequenceSound):
        return _sequence_renderer(
            archive,
            sound,
            system,
            volume=volume,
            pan_mode=pan_mode,
            pan_curve=pan_curve,
            tracks=tracks,
            variation=variation,
            look_ahead=heard_loop is not False,
            known=None if timed is None else timed.ahead,
        )

    if isinstance(sound, WaveSound):
        data = sources.wave_sound_data_of(archive, sound)
        return WaveSoundRenderer(
            data, sound.index, volume=volume, pan_mode=pan_mode, pan_curve=pan_curve, system=system
        )

    if isinstance(sound, StreamSound):
        return _stream_renderer(archive, sound, system, volume, directory, tracks, part=part)

    raise UnsupportedError(f"cannot render {describe(sound)}")


def _sequence_renderer(
    archive: SoundArchive,
    sound: SequenceSound,
    system: SoundSystem,
    *,
    volume: float,
    pan_mode: int,
    pan_curve: int,
    tracks: Collection[int] | None,
    variation: Variation,
    look_ahead: bool = True,
    known: Ahead | None = None,
) -> SequenceRenderer:
    sequence = played_sequence(archive, sound, variation)
    heard = None
    if tracks is not None:
        # JaiSeq has no stored allocation mask. Playback discovers the tracks it opens.
        if sequence.tracks is None:
            numbers = track_numbers(archive, sound, variation)
        else:
            numbers = track_numbers_from_mask(sequence.tracks)

        heard = selection_mask(tracks, numbers, describe(sound))

    # NintendoWare requires a first bank even when tracks later switch banks. JAudio resolves banks by archive ID.
    if not capabilities_of(archive).archive_banks:
        sources.bank_of(sound)

    return SequenceRenderer(
        played_code(archive, sound, sequence, variation),
        sequence.start,
        banks_of(archive, sound),
        volume=volume,
        pan_mode=pan_mode,
        pan_curve=pan_curve,
        tracks=sequence.tracks,
        heard_tracks=heard,
        variables=variation.variables,
        choices=variation.choices,
        channel_priority=sound.channel_priority,
        release_priority_fix=played_value(archive, sound, "release_priority_fix"),
        system=system,
        player_settings=played_settings(archive, sound, variation),
        look_ahead=look_ahead,
        known=known,
    )


def _stream_part(stream: Stream, start: int, end: int) -> Stream:
    audio = stream.audio
    if not 0 <= start < end <= audio.sample_count:
        raise ArgumentError(f"part {start}-{end} is outside the stream's {audio.sample_count} samples")

    channels = [channel[start:end] for channel in audio.channels]
    return Stream(Audio(channels, audio.sample_rate, (0, end - start)), stream.tracks)


def _multi_renderer(
    archive: SoundArchive,
    parts: MultiParts,
    system: SoundSystem,
    volume: float | None,
    directory: ExternalFiles | StrPath | None,
    tracks: Collection[int] | None,
    variation: Variation,
) -> Renderer:
    stream = parts.stream
    if volume is None:
        volume = played_value(archive, stream, "volume") / FULL_VOLUME

    layers = parts.layers(variation)
    lead = _stream_renderer(archive, stream, system, volume, directory, tracks, layers)
    sequence = parts.sequence
    sequence_variation = game_music.sequence_way(archive, parts, variation)
    if sequence is None or sequence_variation is None:
        return lead

    alongside = _sequence_renderer(
        archive,
        sequence,
        system,
        volume=played_value(archive, sequence, "volume") / FULL_VOLUME,
        pan_mode=played_value(archive, sequence, "pan_mode"),
        pan_curve=played_value(archive, sequence, "pan_curve"),
        tracks=None,
        variation=sequence_variation,
    )
    return MixRenderer(lead, [alongside])


def _stream_renderer(
    archive: SoundArchive,
    sound: StreamSound,
    system: SoundSystem,
    volume: float,
    directory: ExternalFiles | StrPath | None,
    tracks: Collection[int] | None,
    track_volumes: Sequence[float] | None = None,
    *,
    part: tuple[int, int] | None = None,
) -> StreamRenderer:
    stream = sources.stream_of(archive, sound, directory)
    if part is not None:
        stream = _stream_part(stream, *part)
    track_flags = sound.track_flags
    if tracks is not None:
        track_flags = track_mask(stream.tracks, tracks)

    # Stored zero means all channels. The renderer expresses that choice as None.
    module = archive_format(archive.family, archive.platform)
    return StreamRenderer(
        stream,
        tracks=track_flags,
        channel_count=sound.channel_count or None,
        volume=volume,
        pitch=played_value(archive, sound, "pitch"),
        main_send=played_value(archive, sound, "main_send"),
        system=system,
        channel_pans=module.stream_pans(archive, sound),
        track_volumes=track_volumes,
    )
