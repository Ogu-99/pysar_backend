"""Raise archive limits to accommodate a sound.

make_room() grows the sound's player capacity and the resource pools stored by the archive version. Limits never shrink.
Formats without explicit resource pools keep their game-defined allocation.
"""

from typing import TYPE_CHECKING

from pysar_core.model.families import stores
from pysar_core.model.items import PlayerLimits, SequenceSound, Sound, StreamSound, WaveSound

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


ONE_SOUND = 1


def make_room(archive: "SoundArchive", sound: Sound) -> None:
    """Reserve enough player capacity and archive resources for a sound in one undoable edit."""
    with archive.history.edit("Reserve sound resources"):
        if sound.player is not None and sound.player.playable_sound_count < ONE_SOUND:
            archive.set(sound.player, playable_sound_count=ONE_SOUND)

        if stores(archive, PlayerLimits, "sequence_sounds"):
            limits = archive.limits
            needed = _needs(sound)
            raised = {name: count for name, count in needed.items() if getattr(limits, name) < count}
            if raised:
                archive.set(limits, **raised)


def _needs(sound: Sound) -> dict[str, int]:
    if isinstance(sound, SequenceSound):
        tracks = sound.track_flags.bit_count()
        return {"sequence_sounds": ONE_SOUND, "sequence_tracks": tracks}

    if isinstance(sound, WaveSound):
        return {"wave_sounds": ONE_SOUND, "wave_tracks": sound.track_count}

    if isinstance(sound, StreamSound):
        needs = {"stream_sounds": ONE_SOUND, "stream_tracks": sound.track_flags.bit_count()}
        # Zero defers channel allocation until the game reads the stream header.
        if sound.channel_count:
            needs["stream_channels"] = sound.channel_count

        return needs

    return {}
