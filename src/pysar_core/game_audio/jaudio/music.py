"""Resolve layered music and playback states for Super Mario Galaxy.

A multi BGM starts a stream and sequence together. Its stream determines duration and selectable tracks. The sequence
supplies chords and optional parts such as Yoshi's drums. Game states mute sequence tracks and set stereo-layer gains.
"""

from dataclasses import dataclass

from pysar_core.errors import PysarCoreError
from pysar_core.model import SoundArchive, sources
from pysar_core.model.items import SequenceSound, Sound, StreamSound
from pysar_core.model.jaudio_game.music import MultiBgm, multi_bgm_of, music_states, muted_in
from pysar_core.model.jaudio_game.profiles import FULL_LAYER, KEEP_LAYER, MusicStates
from pysar_core.playback.options import OWN_WAY, Variation, played_settings
from pysar_core.sequence.jaiseq import CHORD_TRACK

STATE_TRACKS = 16
LAYER_COUNT = 2
FULL_GAIN = 1.0


@dataclass(frozen=True, slots=True)
class MultiParts:
    multi: MultiBgm
    stream: StreamSound
    sequence: SequenceSound | None
    states: MusicStates | None

    def layers(self, variation: Variation = OWN_WAY) -> tuple[float, ...] | None:
        """Resolve the initial stereo-layer gains with any playback override.

        Returns:
            None when every layer starts at full gain.
        """
        if variation.layers is not None:
            return variation.layers

        if self.states is None or not self.states.states:
            return None

        first = self.states.states[0]
        return (_layer(first.layer_a), _layer(first.layer_b))


def _layer(value: int) -> float:
    # No earlier state exists at startup, so KEEP_LAYER retains full gain.
    return FULL_GAIN if value == KEEP_LAYER else value / FULL_LAYER


def multi_parts(archive: SoundArchive, sound: Sound) -> MultiParts | None:
    """Resolve a multi BGM pairing. Return None when its stream is missing."""
    if not isinstance(sound, SequenceSound):
        return None

    multi = multi_bgm_of(archive, sound)
    if multi is None:
        return None

    by_name = {each.name: each for each in archive.sounds}
    stream = by_name.get(multi.stream)
    sequence = by_name.get(multi.sequence)
    if not isinstance(stream, StreamSound):
        return None

    if not isinstance(sequence, SequenceSound):
        sequence = None

    return MultiParts(multi, stream, sequence, music_states(archive, sound))


def sequence_way(archive: SoundArchive, parts: MultiParts, variation: Variation = OWN_WAY) -> Variation | None:
    """Apply explicit track mutes or the game's initial sequence state.

    Returns:
        None when the paired sequence is absent or all its tracks are muted.
    """
    sequence = parts.sequence
    if sequence is None:
        return None

    muted = variation.muted
    if muted is None:
        muted = tuple(played_settings(archive, sequence).get("muted", ()))

    if set(range(STATE_TRACKS)) <= set(muted):
        return None

    return Variation(ports=variation.ports, muted=muted)


def music_variations(archive: SoundArchive, sound: Sound) -> list[Variation]:
    """List distinct profile states and stereo-layer mixes after excluding the initial mix."""
    states = music_states(archive, sound)
    parts = multi_parts(archive, sound)
    if states is None and parts is None:
        return []

    sequence = sound
    if parts is not None and parts.sequence is not None:
        sequence = parts.sequence

    rhythmic = isinstance(sequence, SequenceSound) and CHORD_TRACK in played_settings(archive, sequence).get(
        "muted", ()
    )
    layered = parts is not None and _layer_count(archive, parts.stream) >= LAYER_COUNT
    state_variations: dict[tuple[tuple[int, ...], tuple[float, ...] | None], Variation] = {}
    initial_state: tuple[tuple[int, ...], tuple[float, ...] | None] | None = None
    for number, state in enumerate(() if states is None else states.states):
        muted = tuple(muted_in(state, rhythmic))
        layers = None
        if layered:
            layers = (_layer(state.layer_a), _layer(state.layer_b))

        key = (muted, layers)
        if number == 0:
            initial_state = key
            continue

        trigger = f": {state.trigger}" if state.trigger else ""
        description = f"State {number}{trigger}"
        if key != initial_state and key not in state_variations:
            state_variations[key] = Variation(muted=muted, layers=layers, description=description)

    variations = list(state_variations.values())
    if layered and parts is not None:
        initial_layers = parts.layers() or (FULL_GAIN, FULL_GAIN)
        for layers, description in (
            ((FULL_GAIN, 0.0), "Layer A"),
            ((0.0, FULL_GAIN), "Layer B"),
            ((FULL_GAIN, FULL_GAIN), "Both layers"),
        ):
            if layers != initial_layers and all(variation.layers != layers for variation in variations):
                variations.append(Variation(layers=layers, description=description))

    return variations


def _layer_count(archive: SoundArchive, stream: StreamSound) -> int:
    try:
        return len(sources.stream_tracks(archive, stream, None))
    except PysarCoreError:
        # Profile-defined sequence states remain useful when the stream cannot be opened.
        return 0
