"""Rebuild stream files while preserving track playback settings.

played_stream() captures source audio and effective archive settings. stream_fits() checks whether the target can retain
its track layout. paste_stream() creates the replacement and keep_tracks() restores selected tracks after insertion.
"""

from dataclasses import dataclass
from typing import Any

from pysar_core.codec import nw as nw_audio
from pysar_core.codec import nw4r as nw4r_audio
from pysar_core.codec.audio import Audio
from pysar_core.convert.encoding import encode_file
from pysar_core.filesystem import StrPath
from pysar_core.formats import FileKind
from pysar_core.formats.nw import stm
from pysar_core.formats.nw4r import rstm
from pysar_core.formats.nw4r.rstm import TrackInfoEx
from pysar_core.kind_changes.new_sounds import Encoding, NewSound, stream_path
from pysar_core.model import SoundArchive, sources
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.external_files import ExternalFiles
from pysar_core.model.families import played_value, plays, stores
from pysar_core.model.items import StreamSound, StreamSoundTrack
from pysar_core.model.stream_edits import stored_stream_file
from pysar_core.platform import Family
from pysar_core.sequence.commands import FULL_VOLUME, PAN_CENTER
from pysar_core.sounds import Stream, StreamTrack
from pysar_core.sounds.streams import LPF_OPEN

STEREO = 2

BIQUAD_OFF = 0


@dataclass(frozen=True, slots=True)
class PlayedStream:
    stream: Stream
    pitch: float
    main_send: int
    fx_sends: list[int]


def played_stream(source: SoundArchive, old: StreamSound, directory: ExternalFiles | StrPath | None) -> PlayedStream:
    """Read source audio with its effective pitch and send settings."""
    return PlayedStream(
        sources.stream_of(source, old, directory),
        played_value(source, old, "pitch"),
        played_value(source, old, "main_send"),
        list(played_value(source, old, "fx_sends")),
    )


def stream_fits(target: SoundArchive, played: PlayedStream) -> bool:
    """Check target channel limits and whether track controls can be preserved."""
    tracks = played.stream.tracks
    capabilities = capabilities_of(target)
    channels = played.stream.audio.channel_count
    if channels > capabilities.stream_channels:
        return False

    if len(tracks) > capabilities.stream_tracks:
        return False

    family = target.family
    if family is not Family.NW4R:
        filters = plays(target, StreamSoundTrack, "lpf_freq")
        return filters or not any(filtered(track) for track in tracks)

    if any(filtered(track) for track in tracks):
        return False

    version = target.target.version(FileKind.STREAM)
    return rstm.HEAD_TABLES.available_in(version) or _in_pairs(played.stream)


def paste_stream(
    target: SoundArchive, old: StreamSound, played: PlayedStream, settings: dict[str, Any], encoding: Encoding
) -> NewSound:
    """Create a replacement stream file and sound from prepared playback data.

    Pitch becomes a sample-rate change when the target has no stream pitch setting. Callers must hold a history edit.
    """
    audio = played.stream.audio
    pitch = played.pitch
    if pitch != 1 and not plays(target, StreamSound, "pitch"):
        audio = Audio(audio.channels, round(audio.sample_rate * pitch), audio.loop)
        pitch = 1.0

    tracks = played.stream.tracks
    data = _stream_file(target, audio, tracks, encoding.sample_format)
    path = encoding.stream_path or stream_path(target, old)
    file = stored_stream_file(target, data, path)
    target.add(file)
    values: dict[str, Any] = {"start_position": old.start_position}
    if pitch != 1:
        values["pitch"] = pitch

    if plays(target, StreamSound, "main_send"):
        values["main_send"] = played.main_send

    if plays(target, StreamSound, "fx_sends"):
        buses = capabilities_of(target).aux_buses
        sends = played.fx_sends[:buses]
        values["fx_sends"] = sends + [0] * (buses - len(sends))

    sound = StreamSound(**settings, **values, file=file)
    return NewSound(sound, stream=data)


def keep_tracks(target: SoundArchive, old: StreamSound, new: StreamSound, stream: Stream) -> None:
    """Restore track selection after the new sound's file metadata has been applied."""
    values: dict[str, Any] = {"track_flags": old.track_flags}
    if stores(target, StreamSound, "tracks"):
        values["tracks"] = [_sound_track(target, track) for track in stream.tracks]

    target.set(new, **values)


def _stream_file(target: SoundArchive, audio: Audio, tracks: list[StreamTrack], sample_format: int) -> bytes:
    platform = target.platform
    if target.family is Family.NITRO:
        return encode_file(audio, FileKind.STREAM, target.target, sample_format=sample_format)

    if target.family is Family.NW4R:
        version = target.target.version(FileKind.STREAM)
        stream = nw4r_audio.encode_stream(audio, version, sample_format=sample_format)
        if rstm.HEAD_TABLES.available_in(version):
            stream.tracks = [TrackInfoEx(track.volume, track.pan, list(track.channels)) for track in tracks]

        return rstm.write(stream)

    version = target.target.version(FileKind.STREAM)
    written = nw_audio.encode_stream(audio, encoding=sample_format, platform=platform, version=version)
    if written.tracks is not None:
        written.tracks = [
            stm.TrackInfo(volume=track.volume, pan=track.pan, global_channel_index_table=list(track.channels))
            for track in tracks
        ]

    return stm.write(written)


def _sound_track(target: SoundArchive, track: StreamTrack) -> StreamSoundTrack:
    track_values: dict[str, Any] = {"channels": list(track.channels), "volume": track.volume, "pan": track.pan}
    for name in ("lpf_freq", "biquad_type", "biquad_value", "main_send"):
        if stores(target, StreamSoundTrack, name):
            track_values[name] = getattr(track, name)

    return StreamSoundTrack(**track_values)


def filtered(track: StreamTrack) -> bool:
    return track.lpf_freq != LPF_OPEN or track.biquad_type != BIQUAD_OFF


def _in_pairs(stream: Stream) -> bool:
    count = len(stream.audio.channels)
    firsts = range(0, count, STEREO)
    pairs = [tuple(range(first, min(first + STEREO, count))) for first in firsts]
    tracks = stream.tracks
    mixes = {(track.volume, track.pan) for track in tracks}
    plain = mixes <= {(FULL_VOLUME, PAN_CENTER)}
    return plain and [track.channels for track in tracks] == pairs
