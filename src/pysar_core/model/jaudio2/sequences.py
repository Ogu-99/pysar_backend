"""Derive JAudio2 player settings from the game profile.

Sound-effect ports and music track muting depend on game behavior beyond the sound table. Unknown games use the profile
defaults.
"""

from typing import TYPE_CHECKING, Any

from pysar_core.model.items import SequenceSound
from pysar_core.model.jaudio2.layout import layout_of
from pysar_core.model.jaudio2.versions import is_effect
from pysar_core.sequence.jaiseq import CHORD_TRACK

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


def player_settings(archive: "SoundArchive", sound: SequenceSound) -> dict[str, Any]:
    layout = layout_of(archive)
    if layout is None:
        return {}

    game = layout.game
    synced: dict[str, Any] = {}
    if game.sync_answers is not None:
        synced["sync_answers"] = dict(game.sync_answers)

    return {**synced, **_settings(archive, sound)}


def _settings(archive: "SoundArchive", sound: SequenceSound) -> dict[str, Any]:
    layout = layout_of(archive)
    assert layout is not None
    game = layout.game
    if is_effect(sound):
        ports = dict(game.effect_ports)
        muted: dict[str, Any] = {} if game.rhythm_by_code else {"muted": []}
        return {**muted, "ports": ports} if ports else muted

    bit = game.rhythm_bit
    rhythmic = bit is not None and bool(sound.game_switches & bit)
    from pysar_core.model.jaudio_game.music import start_muted

    stated = start_muted(archive, sound, rhythmic)
    if stated is not None:
        return {"muted": stated}

    if rhythmic:
        return {"muted": [CHORD_TRACK]}

    return {} if game.rhythm_by_code else {"muted": []}
