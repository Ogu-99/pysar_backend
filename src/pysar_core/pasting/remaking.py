"""Rebuild sounds when direct file copying cannot preserve playback.

remade() tries compatible stream tracks and translated sequences before rendering a replacement. It uses kind conversion
for reusable waves and updates group placement and target limits. Callers must already hold a target history edit.
"""

import math
from collections.abc import Sequence

from pysar_core.kind_changes import making
from pysar_core.kind_changes.new_sounds import NewSound
from pysar_core.model import SoundArchive, group_loads
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.items import Group, SequenceSound, Sound, StreamSound, WaveSound, describe
from pysar_core.model.limits import make_room
from pysar_core.model.players import fitting_player
from pysar_core.model.sound_sets import new_wave_sound_set
from pysar_core.model.stream_info import update_stream_info
from pysar_core.pasting import compensation, jaudio_pasting, loudness, porting, sequences, streams, translation
from pysar_core.pasting.jaudio_targets import is_jaudio
from pysar_core.pasting.pastings import Pasted, Pasting
from pysar_core.rendering.systems import SOUND_SYSTEMS
from pysar_core.sequence.bytecode import Sequence as SeqSequence
from pysar_core.sounds import sound_formats


def remade(pasting: Pasting, *, exact: bool = False, rendered: bool = False) -> Pasted[Sound]:
    """Rebuild and insert a sound using the resolved paste settings.

    Args:
        exact: Reject approximate sequence translations and compensate for resampling differences.
        rendered: Force rendered audio instead of retaining source playback commands.
    """
    if is_jaudio(pasting.target):
        return jaudio_pasting.remade(pasting, exact=exact, rendered=rendered)

    notes: list[str] = []
    played = None
    old = pasting.old
    if isinstance(old, StreamSound) and pasting.same_kind and not rendered:
        played = _fitting_stream(pasting, old, notes)

    new = _made(pasting, played, notes, exact=exact, rendered=rendered)
    target = pasting.target
    channels = 1
    if new.stream is not None:
        formats = sound_formats(target.family, target.platform)
        channels = formats.stream_layout(new.stream).channel_count

    kind = type(new.sound)
    new.sound.player = fitting_player(target, kind, pasting.player, channels)
    if new.sound.name is not None:
        new.sound.name = target.free_name(new.sound, new.sound.name)

    target.add(new.sound, pasting.index)
    _settled(target, new, pasting.groups)
    pasted = new.sound
    if isinstance(old, StreamSound) and isinstance(pasted, StreamSound) and played:
        streams.keep_tracks(target, old, pasted, played.stream)

    if is_jaudio(pasting.source):
        _as_loud(pasting, pasted, notes)

    return Pasted(pasted, notes)


def _as_loud(pasting: Pasting, sound: Sound, notes: list[str]) -> None:
    target = pasting.target
    factor = loudness.gain(pasting.source, pasting.old, target, sound, pasting.directory)
    if factor is None:
        return

    wanted = round(sound.volume * factor)
    volume = min(max(wanted, 0), making.MAX_VOLUME)
    target.set(sound, volume=volume)
    if wanted > volume:
        decibels = round(loudness.DECIBELS_PER_AMPLITUDE * math.log10(wanted / volume), 1)
        notes.append(f"playback of {describe(sound)} is {decibels} dB quieter than the source")


def _fitting_stream(pasting: Pasting, old: StreamSound, notes: list[str]) -> streams.PlayedStream | None:
    target = pasting.target
    played = streams.played_stream(pasting.source, old, pasting.directory)
    if streams.stream_fits(target, played):
        return played

    notes.append(f"mixed tracks of {describe(old)}: {target.platform.value} streams cannot preserve their settings")
    return None


def _made(
    pasting: Pasting, played: streams.PlayedStream | None, notes: list[str], *, exact: bool, rendered: bool
) -> NewSound:
    old, target, kind = pasting.old, pasting.target, pasting.new_kind
    if isinstance(old, StreamSound) and played is not None:
        settings = making.common_settings(old, target, StreamSound)
        settings["volume"] = old.volume
        return streams.paste_stream(target, old, played, settings, pasting.encoding)

    if isinstance(old, SequenceSound) and pasting.same_kind and not rendered:
        sequence = _pasted_sequence(pasting, old, notes, exact=exact)
        if sequence is not None:
            notes += sequence.notes
            return sequence

    played_wave, volume = making.what_to_play(
        pasting.source, old, target, kind, pasting.directory, rendered=rendered, tracks=pasting.stream_tracks
    )
    if played_wave.rendered:
        notes.append(f"used rendered audio for {describe(old)}")

    new = making.new_sound(old, target, kind, played_wave, volume, pasting.encoding)
    notes += new.notes
    return new


def _pasted_sequence(pasting: Pasting, old: SequenceSound, notes: list[str], *, exact: bool) -> NewSound | None:
    target = pasting.target
    label = sequences.label_of(old)
    if porting.ports(pasting.source, target):
        return _ported_sequence(pasting, old, label, notes, exact=exact)

    dialect = sequences.dialect_of(target)
    first = sequences.starts_first(target)
    played = sequences.played_code(pasting.source, old, label, dialect, first=first)
    translated = translation.translated(played)
    if translated is None or (exact and translated.notes):
        return None

    code = translated.played
    if exact:
        source_system = SOUND_SYSTEMS[pasting.source.family]
        target_system = SOUND_SYSTEMS[target.family]
        code = compensation.compensated(code, source_system, target_system)

    settings = making.common_settings(old, target, SequenceSound)
    settings["volume"] = old.volume
    new = sequences.paste_sequence(target, old, code, settings, pasting.encoding, exact=exact)
    if new is not None:
        notes += translated.notes

    return new


def _ported_sequence(
    pasting: Pasting, old: SequenceSound, label: str, notes: list[str], *, exact: bool
) -> NewSound | None:
    target = pasting.target
    port = porting.ported_to_seq(pasting.source, old, target, label)
    if port is None or (exact and port.notes):
        return None

    settings = making.common_settings(old, target, SequenceSound)
    settings["volume"] = old.volume
    code = port.sequence
    if not isinstance(code, SeqSequence):
        return None

    new = sequences.paste_one_bank(target, old, code, port.label, port.bank, settings, pasting.encoding, exact=exact)
    if new is not None:
        notes += port.notes

    return new


def _settled(target: SoundArchive, new: NewSound, groups: Sequence[Group]) -> None:
    sound = new.sound
    stores_files = capabilities_of(target).stores(Group, "items")
    for group in groups:
        if stores_files:
            for file in new.files:
                target.add_to_group(group, file)
        elif not isinstance(sound, StreamSound):
            group_loads.load(target, group, sound)
    if isinstance(sound, StreamSound) and new.stream is not None:
        update_stream_info(target, sound, new.stream)

    if isinstance(sound, WaveSound) and capabilities_of(target).sound_sets:
        new_wave_sound_set(target, sound)

    make_room(target, sound)
