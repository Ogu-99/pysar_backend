"""Prepare audio and shared settings for a replacement sound.

what_to_play() chooses between reusing a wave and rendering the source. new_sound() builds files for the target archive.
Pasting uses the same pipeline across platforms. Callers group model changes in a history edit.
"""

from copy import deepcopy
from dataclasses import replace
from typing import Any

from pysar_core.filesystem import StrPath
from pysar_core.kind_changes import new_sounds, panning, playing
from pysar_core.kind_changes.new_sounds import Encoding, NewSound
from pysar_core.kind_changes.played import PlayedWave
from pysar_core.model import SoundArchive, wave_contents
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.external_files import ExternalFiles
from pysar_core.model.families import played_value, stores
from pysar_core.model.items import SequenceSound, Sound, Sound3D, StreamSound, WaveSound
from pysar_core.rendering.systems import SOUND_SYSTEMS

MAX_VOLUME = 255

COMMON_SETTINGS = (
    "name",
    "player",
    "player_priority",
    "remote_filter",
    "pan_mode",
    "pan_curve",
    "actor_player_id",
    "front_bypass",
)

BUILDERS = {
    SequenceSound: new_sounds.sequence_sound,
    WaveSound: new_sounds.wave_sound,
    StreamSound: new_sounds.stream_sound,
}


def what_to_play(
    source: SoundArchive,
    old: Sound,
    target: SoundArchive,
    kind: type[Sound],
    directory: ExternalFiles | StrPath | None,
    *,
    rendered: bool = False,
    tracks: playing.TrackGroups | None = None,
) -> tuple[PlayedWave, int]:
    """Prepare a playable wave and the replacement sound's volume.

    Reuse stored data when the target can reproduce its settings. Otherwise render at the target hardware's sample rate.

    Args:
        rendered: Force rendering even when one source wave could be reused.
        tracks: Sequence-track groups to render as separate stereo pairs. None renders every track together.
    """
    played = None
    if not rendered and tracks is None:
        played = playing.played_wave(source, old, directory)

    if played is not None and new_sounds.fits(target, kind, played):
        volume = _same_volume(source, old, target, kind, played)
        if volume is not None:
            return _carried(source, target, played), volume

    rate = SOUND_SYSTEMS[target.family].output_rate
    played = playing.rendered(source, old, directory, sample_rate=rate, tracks=tracks)
    mono = played.audio.channel_count > new_sounds.wave_channels(target, kind)
    if mono and tracks is None:
        played = replace(played, audio=playing.mixed_down(played.audio))

    factor = _volume_factor(source, old, target, kind, played)
    if factor is None:
        factor = 1.0

    volume = round(old.volume * played.gain * factor)
    if volume > MAX_VOLUME:
        render_volume = old.volume * factor / MAX_VOLUME
        played = playing.rendered(source, old, directory, volume=render_volume, sample_rate=rate, tracks=tracks)
        if mono and tracks is None:
            played = replace(played, audio=playing.mixed_down(played.audio))
        volume = MAX_VOLUME

    return played, volume


def new_sound(
    old: Sound, target: SoundArchive, kind: type[Sound], played: PlayedWave, volume: int, encoding: Encoding
) -> NewSound:
    """Create replacement files and copy shared settings into a new sound.

    The caller must already hold a history edit. The returned sound has not replaced the original archive entry.
    """
    settings = common_settings(old, target, kind)
    settings["volume"] = volume
    new = BUILDERS[kind](target, old, played, settings, encoding)
    _platform_defaults(target, new.sound)
    return new


def _platform_defaults(target: SoundArchive, sound: Sound) -> None:
    # Preserve explicit nondefault settings so serialization can reject unsupported values.
    fresh = type(sound)(name=None, file=None, player=None)
    for (owner, name), value in capabilities_of(target).unstored.items():
        if isinstance(sound, owner) and getattr(sound, name) == getattr(fresh, name):
            setattr(sound, name, deepcopy(value))


def common_settings(old: Sound, target: SoundArchive, kind: type[Sound]) -> dict[str, Any]:
    """Copy shared settings supported by the target kind and platform.

    User parameters are resized to the target count. Wii 3D decay ratios are rounded to their stored precision.
    """
    settings: dict[str, Any] = {name: getattr(old, name) for name in COMMON_SETTINGS if stores(target, kind, name)}
    count = capabilities_of(target).user_params
    params = list(old.user_params[:count])
    if not stores(target, kind, "user_params"):
        params = []

    settings["user_params"] = params + [0] * (count - len(params))
    settings["sound_3d"] = None
    if old.sound_3d is not None and stores(target, kind, "sound_3d"):
        settings["sound_3d"] = _sound_3d(old.sound_3d, target)

    return settings


def _sound_3d(sound_3d: Sound3D, target: SoundArchive) -> Sound3D:
    steps = capabilities_of(target).decay_ratio_steps
    if steps is None:
        return replace(sound_3d)

    step = min(max(round(sound_3d.decay_ratio * steps), 0), steps - 1)
    return replace(sound_3d, decay_ratio=step / steps)


def _carried(source: SoundArchive, target: SoundArchive, played: PlayedWave) -> PlayedWave:
    stored = played.stored
    if stored is None or source is target:
        return played

    same = source.family is target.family and source.platform is target.platform
    if not same:
        return replace(played, stored=None)

    data = wave_contents.waves(source, stored.wave_archive)[stored.index]
    return replace(played, stored=None, wave_file=data)


def _same_volume(
    source: SoundArchive, old: Sound, target: SoundArchive, kind: type[Sound], played: PlayedWave
) -> int | None:
    factor = _volume_factor(source, old, target, kind, played)
    if factor is None:
        return None

    volume = round(old.volume * played.gain * factor)
    return volume if volume <= MAX_VOLUME else None


def _volume_factor(
    source: SoundArchive, old: Sound, target: SoundArchive, kind: type[Sound], played: PlayedWave
) -> float | None:
    target_panning = panning.STREAM_PANNING
    if kind is not StreamSound:
        pan_mode = played_value(source, old, "pan_mode")
        target_panning = pan_mode, played_value(source, old, "pan_curve")

    system = SOUND_SYSTEMS[target.family]
    return panning.volume_factor(played, target_panning, system)
