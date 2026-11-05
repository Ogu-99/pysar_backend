"""Prepare archive sequence players and inspect their performances.

Archive caches own decoded code. Players receive independent track state and the sound's bank settings. MIDI conversion
uses the same variation settings as playback. Game-specific multi BGMs can substitute their paired sequence.
"""

from typing import NamedTuple

from pysar_core.convert.midi import to_midi
from pysar_core.errors import NotFoundError, RenderError, UnsupportedError
from pysar_core.game_audio.jaudio import music
from pysar_core.model import SoundArchive, sources
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.families import language_of_archive, played_value
from pysar_core.model.items import SequenceSound, Sound, describe
from pysar_core.model.sequence_code import shared_code
from pysar_core.opening import Source, open
from pysar_core.playback.options import OWN_WAY, Variation, played_settings
from pysar_core.rendering.engine import file_values
from pysar_core.rendering.instruments import Banks
from pysar_core.rendering.systems import SOUND_SYSTEMS
from pysar_core.sequence.bytecode import Sequence
from pysar_core.sequence.commands import FIRST_TRACK, TRACKS, AllocTrack, Command
from pysar_core.sequence.events import TrackStart
from pysar_core.sequence.jaiseq import Bytecode
from pysar_core.sequence.jaiseq import Sequence as JaiSequence
from pysar_core.sequence.languages import AnySequence, PlayedCode, SeqLanguage, language_for
from pysar_core.sequence.playing import DEFAULT_MAX_TICKS, Performance, SequencePlayer, perform
from pysar_core.sequence.voices import VoiceModel


class PlayedSequence(NamedTuple):
    """Keep decoded code with its starting command and track allocation.

    tracks is the SEQ allocation mask. None means the language opens its own tracks.
    """

    sequence: AnySequence
    start: str | Command
    tracks: int | None


def played_sequence(archive: SoundArchive, sound: SequenceSound, variation: Variation = OWN_WAY) -> PlayedSequence:
    """Resolve the code and start point for one playback variation.

    The returned archive code is a shared read-only snapshot. Drafts must use a language supported by the archive.
    """
    if variation.sequence is None and variation.start is None:
        sequence, start = sources.code_of(archive, sound)
        return PlayedSequence(sequence, start, _tracks_of(sound, sequence))

    played: AnySequence
    if variation.sequence is not None:
        played = variation.sequence
        _check_language(archive, sound, played)
    else:
        played = sources.code_of(archive, sound)[0]

    label = start_label(played, variation.start)
    command = played.labels[label]
    tracks = _tracks_of(sound, played)
    if isinstance(command, AllocTrack) and not command.conditional:
        tracks = command.tracks | FIRST_TRACK

    return PlayedSequence(played, label, tracks)


def _tracks_of(sound: SequenceSound, sequence: AnySequence) -> int | None:
    return sound.track_flags if isinstance(sequence, Sequence) else None


def _check_language(archive: SoundArchive, sound: SequenceSound, sequence: AnySequence) -> None:
    language = language_of_archive(archive)
    if (isinstance(language, SeqLanguage) and isinstance(sequence, Sequence)) or language.takes(sequence):
        return

    other = language_for(sequence).name
    raise UnsupportedError(f"cannot play {other!r} code for {describe(sound)}: expected {language.name!r}")


def start_label(sequence: AnySequence, label: str | None) -> str:
    """Choose an explicit start label or the sequence's first label.

    Raises:
        RenderError: If no label is available.
        NotFoundError: If the requested label is absent.
    """
    if label is None:
        if not sequence.labels:
            raise RenderError("sequence has no label to start at")

        return next(iter(sequence.labels))

    if label not in sequence.labels:
        raise NotFoundError(f"sequence has no label {label!r}")

    return label


def sequence_player(
    archive: SoundArchive,
    sound: SequenceSound,
    variation: Variation = OWN_WAY,
    *,
    record_draws: bool = False,
    voices: VoiceModel | None = None,
) -> SequencePlayer:
    """Create a player with the archive family's engine settings.

    Args:
        voices: Optional note timing and allocation model. None resolves the sound's banks.

    Raises:
        UnsupportedError: If a variation uses options that its sequence language cannot represent.
    """
    played = played_sequence(archive, sound, variation)
    return language_of_archive(archive).player(
        played_code(archive, sound, played, variation),
        played.start,
        tracks=played.tracks,
        variables=variation.variables,
        channel_priority=sound.channel_priority,
        choices=variation.choices,
        record_draws=record_draws,
        voices=banks_of(archive, sound) if voices is None else voices,
        voice_limit=SOUND_SYSTEMS[archive.family].voices,
        release_priority_fix=played_value(archive, sound, "release_priority_fix"),
        **played_settings(archive, sound, variation),
    )


def variation_to_midi(
    archive: SoundArchive, sound: SequenceSound, variation: Variation = OWN_WAY, *, max_ticks: int = DEFAULT_MAX_TICKS
) -> bytes:
    """Record one performance as MIDI with the selected playback overrides.

    A multi BGM uses its paired sequence and track mutes. A missing paired sequence raises RenderError. Sequence drafts
    play directly without multi BGM substitution.
    """
    sound, variation = _midi_way(archive, sound, variation)
    played = played_sequence(archive, sound, variation)
    return to_midi(
        played_code(archive, sound, played, variation),
        played.start,
        tracks=played.tracks,
        variables=variation.variables,
        choices=variation.choices,
        name=sound.name,
        max_ticks=max_ticks,
        player_settings=played_settings(archive, sound, variation),
    )


def _midi_way(archive: SoundArchive, sound: SequenceSound, variation: Variation) -> tuple[SequenceSound, Variation]:
    # Draft code must not be replaced by the game profile's paired sequence.
    parts = None if variation.sequence is not None else music.multi_parts(archive, sound)
    if parts is None:
        return sound, variation

    if parts.sequence is None:
        stream = parts.stream.name or "its stream"
        raise RenderError(f"cannot export {describe(sound)} as MIDI: stream {stream!r} has no paired sequence")

    # MIDI export retains notes even when the selected state mutes every track.
    way = music.sequence_way(archive, parts, variation) or Variation(ports=variation.ports)
    return parts.sequence, way


def played_code(
    archive: SoundArchive, sound: SequenceSound, played: PlayedSequence, variation: Variation = OWN_WAY
) -> PlayedCode:
    """Prepare player code while retaining archive decoding caches.

    JaiSeq players share cached Bytecode for archive sequences. Draft sequences receive their own Bytecode.
    """
    sequence = played.sequence
    if variation.sequence is None:
        return shared_code(archive, sound, sequence)

    return Bytecode(sequence) if isinstance(sequence, JaiSequence) else sequence


def track_numbers(archive: SoundArchive, sound: SequenceSound, variation: Variation = OWN_WAY) -> list[int]:
    """List allocated SEQ tracks or the JaiSeq tracks opened before playback ends or loops."""
    played = played_sequence(archive, sound, variation)
    if played.tracks is not None:
        return [number for number in range(TRACKS) if played.tracks >> number & 1]

    player = sequence_player(archive, sound, variation)
    with file_values():
        events = perform(player).events

    return sorted({event.track for event in events if isinstance(event, TrackStart)})


def banks_of(archive: SoundArchive, sound: SequenceSound) -> Banks:
    """Resolve bank instruments with the archive's envelope clock.

    JAudio selects banks by archive-wide bank IDs. Other families use the banks assigned directly to the sound.
    """
    if capabilities_of(archive).archive_banks:
        return sources.numbered_instruments(archive)

    instruments = [None if bank is None else sources.instruments_of(archive, bank) for bank in sound.banks]
    return Banks(instruments, SOUND_SYSTEMS[archive.family].envelope_seconds)


def performance(
    source: Source,
    name: Sound | str | int,
    *,
    variation: Variation = OWN_WAY,
    loops: int = 0,
    max_ticks: int = DEFAULT_MAX_TICKS,
) -> Performance:
    """Run a sequence without rendering audio.

    Args:
        loops: Extra loop repetitions after the first traversal.
        max_ticks: Tick limit for sequences that do not end within the requested repetitions.
    """
    archive = open(source)
    if not isinstance(archive, SoundArchive):
        raise UnsupportedError(f"file type {archive.magic!r} holds no sequence sounds")

    sound = sources.find_sound(archive, name)
    if not isinstance(sound, SequenceSound):
        raise UnsupportedError(f"cannot perform {describe(sound)}: it does not play a sequence")

    player = sequence_player(archive, sound, variation)
    # Performance inspection tolerates stored instrument values outside the editable range.
    with file_values():
        return perform(player, loops=loops, max_ticks=max_ticks)
