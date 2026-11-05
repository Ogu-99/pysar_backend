"""Render decoded stream tracks with their channel routing.

StreamRenderer applies track selection and console mix settings. JAudio channel routing follows its own volume and
panning rules.
"""

from collections.abc import Sequence

from pysar_core.codec.audio import Audio
from pysar_core.rendering import _engine
from pysar_core.rendering.engine import DEFAULT_PAN_CURVE, DEFAULT_PAN_MODE, TRACK_PARAMETERS, Renderer, sound_pan
from pysar_core.rendering.systems import WII, SoundSystem
from pysar_core.sequence.commands import FULL_VOLUME
from pysar_core.sequence.events import TrackParameter
from pysar_core.sounds import Stream, StreamTrack

DEFAULT_TRACKS = 1
ENVELOPE = (127, 0, 127, 127, 127)
AUTO_MIXER = 0xFFFF
PAIR_PANS = (0.0, 1.0)
MIDDLE = 0.5
# A single JAudio1 channel feeds both stereo outputs.
JAUDIO1_PAIR_LINES = ((0x0100,), (0x0200,))
JAUDIO1_SINGLE_LINES = (0x0150, 0x0210)
JAUDIO1_MIX_LINES = 6


class StreamRenderer(Renderer):
    def __init__(
        self,
        stream: Stream,
        *,
        tracks: int = DEFAULT_TRACKS,
        channel_count: int | None = None,
        volume: float = 1.0,
        pitch: float = 1.0,
        main_send: int = FULL_VOLUME,
        system: SoundSystem = WII,
        channel_pans: Sequence[float] | None = None,
        track_volumes: Sequence[float] | None = None,
    ) -> None:
        super().__init__(volume, DEFAULT_PAN_MODE, DEFAULT_PAN_CURVE, system)
        audio = stream.audio
        played = played_tracks(stream, tracks, channel_count, system)
        for number, track, indices in played:
            gain = 1.0
            if track_volumes is not None and number < len(track_volumes):
                gain = track_volumes[number]

            if gain <= 0:
                continue

            if system.jaudio_voices:
                self._play_channels(audio, track, indices, pitch, channel_pans, gain)
                continue

            channels = [audio.channels[index] for index in indices]
            track_audio = Audio(channels, audio.sample_rate, audio.loop)

            send = max(main_send + track.main_send - FULL_VOLUME, 0)
            self._set_mix(number, track, send)

            self._play_wave(
                number,
                track_audio,
                pitch=pitch,
                volume=track.volume / FULL_VOLUME * gain,
                pan=sound_pan(track.pan),
                envelope=ENVELOPE,
            )

    def _play_channels(
        self,
        audio: Audio,
        track: StreamTrack,
        indices: Sequence[int],
        pitch: float,
        pans: Sequence[float] | None,
        gain: float = 1.0,
    ) -> None:
        mix = TRACK_PARAMETERS[TrackParameter.JAI_MIX]
        for place, index in enumerate(indices):
            pan = MIDDLE
            if pans is not None and index < len(pans):
                pan = pans[index]
            elif len(indices) == len(PAIR_PANS):
                pan = PAIR_PANS[place]

            if self.system.jaudio1_voices:
                self._set_lines(index, _jaudio1_lines(place, len(indices)))
            else:
                _engine.set_track(self._engine, index, mix, AUTO_MIXER, 0)

            channel = Audio([audio.channels[index]], audio.sample_rate, audio.loop)
            self._play_wave(
                index,
                channel,
                pitch=pitch,
                volume=track.volume / FULL_VOLUME * gain,
                pan=2 * pan - 1,
                envelope=ENVELOPE,
            )

    def _set_lines(self, track: int, lines: tuple[int, ...]) -> None:
        mix = TRACK_PARAMETERS[TrackParameter.JAI_MIX]
        for line in range(JAUDIO1_MIX_LINES):
            value = lines[line] if line < len(lines) else 0
            _engine.set_track(self._engine, track, mix, value, line)

    def stop(self) -> None:
        self._mark_stopped()
        for voice in self._sounding:
            _engine.stop(self._engine, voice)

        self._sounding.clear()


def _jaudio1_lines(place: int, channels: int) -> tuple[int, ...]:
    if channels == len(JAUDIO1_PAIR_LINES):
        return JAUDIO1_PAIR_LINES[place]

    return JAUDIO1_SINGLE_LINES


def played_tracks(
    stream: Stream, tracks: int, channel_count: int | None, system: SoundSystem
) -> list[tuple[int, StreamTrack, list[int]]]:
    loaded = len(stream.audio.channels)
    if channel_count is not None:
        loaded = min(loaded, channel_count)
    played = []
    for number, track in enumerate(stream.tracks[: system.stream_tracks]):
        indices = [index for index in track.channels if 0 <= index < loaded]
        if tracks >> number & 1 and indices:
            played.append((number, track, indices))

    return played
