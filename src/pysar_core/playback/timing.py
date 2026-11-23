"""Measure sound duration without rendering its audio.

duration() follows sequence playback and sample metadata to find the first audible loop or end.
timed_performance() also returns the sequence performance used for that estimate. Unknown ends have no fixed duration.
"""

from collections.abc import Callable
from dataclasses import replace
from functools import partial

from pysar_core.codec.audio import Audio
from pysar_core.errors import UnsupportedError
from pysar_core.filesystem import StrPath
from pysar_core.formats import FileKind
from pysar_core.game_audio.jaudio.music import multi_parts
from pysar_core.model import SoundArchive, sources
from pysar_core.model.external_files import ExternalFiles
from pysar_core.model.families import is_se_engine, played_value
from pysar_core.model.items import SequenceSound, StreamSound, WaveSound, describe
from pysar_core.model.loose_files import LooseFile
from pysar_core.model.sources import SoundSelector, find_sound
from pysar_core.opening import Source, opened
from pysar_core.playback import sequences
from pysar_core.playback.options import OWN_WAY, Variation
from pysar_core.playback.sources import stream_of, wave_index
from pysar_core.rendering.engine import NoteLoop, file_values, note_loop
from pysar_core.rendering.held_notes import settles_late
from pysar_core.rendering.instruments import Banks, note_envelope, note_pitch, played_key
from pysar_core.rendering.systems import SOUND_SYSTEMS, SoundSystem
from pysar_core.rendering.table_voices import settle_of
from pysar_core.sequence.events import EndReason, Event, NoteOn
from pysar_core.sequence.heard_ahead import Ahead
from pysar_core.sequence.holding import HoldWatch, held_later, next_time_through, quiet_from, silent_tail
from pysar_core.sequence.periods import heard_loop_of
from pysar_core.sequence.playing import Performance, SequencePlayer, perform
from pysar_core.sequence.voices import VoiceModel
from pysar_core.sounds import sound_formats
from pysar_core.sounds.timing import Duration

# Summed tick times can fall just below an exact frame boundary.
FRAME_TOLERANCE = 1e-9

LONGEST_SECONDS = 3600.0


HOLDING_ENDS = (EndReason.ENDLESS_NOTES, EndReason.STALLED)


def duration(
    source: Source | Audio,
    name: SoundSelector | None = None,
    *,
    directory: ExternalFiles | StrPath | None = None,
    variation: Variation | None = None,
) -> Duration:
    """Estimate the first audible loop or end of a sound.

    Source selection follows playback.playing.render(). JAudio1 sound-effect engines have no fixed end.
    """
    opened_source = opened(source)
    if not isinstance(opened_source, SoundArchive):
        if variation is not None:
            raise UnsupportedError("variations require an archive sequence sound")

        return _duration_on_its_own(opened_source, name)

    sound = find_sound(opened_source, name)

    # Layered JAudio music follows its stream duration. The paired sequence controls playback.
    parts = multi_parts(opened_source, sound)
    if parts is not None:
        return duration(opened_source, parts.stream, directory=directory)

    if isinstance(sound, SequenceSound):
        if is_se_engine(opened_source, sound):
            return Duration(None)

        return _sequence_duration(opened_source, sound, variation or OWN_WAY)[0]

    if variation is not None:
        raise UnsupportedError("variations require an archive sequence sound")

    if isinstance(sound, WaveSound):
        data = sources.wave_sound_data_of(opened_source, sound)
        entry = data.entries[sound.index]
        if entry.wave is None:
            return Duration(0.0)

        # The header says how long the wave plays. Decoding the wave for that
        # takes most of the time of timing a game's wave sounds.
        wave = data.waves.summary(entry.wave)
        rate = wave.sample_rate * entry.pitch
        played = None if wave.loop_start is None else (wave.loop_start, wave.sample_count)
        timed = _timed(wave.sample_count, rate, played)
        clock = SOUND_SYSTEMS[opened_source.family].envelope_seconds
        loop = note_loop(wave, entry.pitch, entry.envelope, envelope_seconds=clock)
        return _settled(timed, loop)

    if isinstance(sound, StreamSound):
        timing = sources.stream_timing(opened_source, sound, directory)
        rate = timing.sample_rate * played_value(opened_source, sound, "pitch")
        return _timed(timing.sample_count, rate, timing.loop)

    raise UnsupportedError(f"cannot measure duration for {describe(sound)}: no playable source")


def timed_performance(
    source: Source | Audio,
    name: SoundSelector | None = None,
    *,
    directory: ExternalFiles | StrPath | None = None,
    variation: Variation | None = None,
    voices: Callable[[Banks], VoiceModel] | None = None,
    performer: Callable[[SequencePlayer], Performance] = perform,
) -> tuple[Duration, Performance | None]:
    """Return a duration and the sequence performance used to measure it.

    The performance is None for sources timed from sample metadata or with no fixed playback end.

    Args:
        voices: Build a voice model from the sound's banks for the initial sequence pass.
            Later timing analysis uses the original banks.
        performer: Plays the initial sequence pass in place of perform(). It
            has to return what perform(player) would return. Pass one to watch
            the player while it plays. A performer may raise to give up the
            timing. Later timing analysis plays its own players with perform().
    """
    opened_source = opened(source)
    if isinstance(opened_source, SoundArchive):
        sound = find_sound(opened_source, name)
        if (
            isinstance(sound, SequenceSound)
            and multi_parts(opened_source, sound) is None
            and not is_se_engine(opened_source, sound)
        ):
            return _sequence_duration(opened_source, sound, variation or OWN_WAY, voices, performer)

    return duration(opened_source, name, directory=directory, variation=variation), None


def _sequence_duration(
    archive: SoundArchive,
    sound: SequenceSound,
    variation: Variation = OWN_WAY,
    voices: Callable[[Banks], VoiceModel] | None = None,
    performer: Callable[[SequencePlayer], Performance] = perform,
) -> tuple[Duration, Performance]:
    banks = sequences.banks_of(archive, sound)
    voice_model = banks if voices is None else voices(banks)
    player = sequences.sequence_player(archive, sound, variation, voices=voice_model)

    with file_values():
        performance = performer(player)

    timing = _played_duration(archive, sound, variation, banks, player, performance)

    # Loop metadata is irrelevant when the audible sound ends before the loop.
    over = quiet_from(performance, player.silences) is not None
    loop = None if over else performance.loop
    heard = None if timing.ahead is None else timing.ahead.heard
    ahead = Ahead(loop, player.tick, heard)
    if timing.seconds is not None and timing.seconds > LONGEST_SECONDS:
        return Duration(None, holds=timing.holds, ahead=ahead), performance

    return replace(timing, ahead=ahead), performance


def _played_duration(
    archive: SoundArchive,
    sound: SequenceSound,
    variation: Variation,
    banks: Banks,
    player: SequencePlayer,
    performance: Performance,
) -> Duration:

    quiet = quiet_from(performance, player.silences)
    if quiet is not None:
        return Duration(quiet)

    system = SOUND_SYSTEMS[archive.family]
    loop = performance.loop
    if loop is not None:
        again = partial(sequences.sequence_player, archive, sound, variation, voices=banks)
        holding = _holding_loop(banks, performance, player, system, again)
        if holding is not None:
            return holding

        tail = silent_tail(performance)
        if tail is not None:
            return Duration(tail)

        heard = _heard_loop(banks, performance, player, again)
        if heard is not None:
            return heard

        return Duration(loop.end_time, (loop.start_time, loop.end_time))

    end = performance.end
    if end is None:
        return Duration(None)

    # A sequence that waits for the game without a wait command hangs the
    # player, like Pikmin 2's music that the game conducts. When it played no
    # note before, the time the player gave up says nothing about its length.
    if end.reason is EndReason.HUNG and not any(isinstance(event, NoteOn) for event in performance.events):
        return Duration(None)

    if end.reason in HOLDING_ENDS and performance.held:
        return _held_duration(banks, performance, system)

    if performance.sounding_until is None:
        return Duration(None)

    return Duration(max(performance.duration, performance.sounding_until))


def _heard_loop(
    banks: Banks, performance: Performance, player: SequencePlayer, again: Callable[[], SequencePlayer]
) -> Duration | None:
    with file_values():
        loop = heard_loop_of(performance, player.silences, again, banks)

    if loop is None:
        return None

    region = (loop.start_time, loop.end_time)
    return Duration(loop.end_time, region, heard=True, ahead=Ahead(None, 0, loop))


def _holding_loop(
    banks: Banks,
    performance: Performance,
    player: SequencePlayer,
    system: SoundSystem,
    again: Callable[[], SequencePlayer],
) -> Duration | None:
    loop = performance.loop
    watch = HoldWatch()
    watch.add(performance.events)
    notes = None if loop is None else watch.held_notes(loop, player.held_voices)
    if loop is not None and notes is None and held_later(watch, loop):
        # A fade-in can delay held-note detection until the second pass.
        player = again()
        with file_values():
            performance = perform(player, loops=1)

        watch = HoldWatch()
        watch.add(performance.events)
        loop = next_time_through(loop)
        notes = watch.held_notes(loop, player.held_voices)

    if loop is None or notes is None:
        return None

    unheld = player.unheld_until
    # Ignore release tails from retriggered notes when finding the held section.
    if watch.strikes_again:
        unheld = _unheld_at(again(), watch.last_change + 1)

    since = max(watch.last_change_time, unheld)
    holding = replace(performance, duration=since, held=notes)
    loops = held_loops(banks, holding, system)
    if loops is None or settles_late(loop, loops):
        return None

    return _held_duration(banks, holding, system)


def _held_duration(banks: Banks, performance: Performance, system: SoundSystem) -> Duration:

    loops = held_loops(banks, performance, system)
    if loops is None:
        return Duration(None, holds=True)

    frames_in = system.frames_in
    ends = []
    for since, loop in loops:
        end = since + loop.end_of_pass(0)
        ends.append((frames_in(end), loop.seconds, end))

    # The last wave to finish its first pass determines the audible loop. Other waves may drift.
    end_frame, length, held_end = max(ends)
    longest = max(loop.seconds for _, loop in loops)

    stopped = _frame_start(performance.duration, system)
    # A later sequence end extends the held region by its longest wave loop.
    if frames_in(stopped) > end_frame and longest > 0:
        return Duration(stopped + longest, (stopped, stopped + longest), holds=True)

    seconds = max(performance.duration, held_end)
    start = max(seconds - length, 0.0)
    return Duration(seconds, (start, seconds), holds=True)


def held_loops(banks: Banks, performance: Performance, system: SoundSystem) -> list[tuple[float, NoteLoop]] | None:
    """Measure the loops of notes held at the end of a performance.

    Returns:
        Pairs of loop start times in seconds and wave-loop metadata. None means a held note cannot repeat.
    """
    loops = []
    for note in performance.held:
        timed = _loop_of(banks, note, performance.events, system)
        if timed is None:
            return None

        loops.append(timed)

    return loops


def _loop_of(banks: Banks, note: NoteOn, events: list[Event], system: SoundSystem) -> tuple[float, NoteLoop] | None:

    bank = banks.bank(note.bank)
    played = (note.program, played_key(note), note.velocity)
    instrument = None if bank is None else bank.find(*played)
    if bank is None or instrument is None:
        return None

    settled = None
    if system.jaudio_voices and instrument.oscillators is not None:
        settled = settle_of(instrument, note)

    # Decoded audio of every held note would fill the decoded-wave budget of
    # a process that only times sounds.
    wave = bank.summary(instrument.wave)
    if not wave.channel_count:
        return None

    envelope = note_envelope(note, instrument)
    pitch = note_pitch(instrument, note.key)
    clock = system.envelope_seconds
    loop = note_loop(wave, pitch, envelope, settled=settled, envelope_seconds=clock)
    since, key = _frame_start(note.time, system), note.key
    for event in events:
        if loop is None:
            return None

        if not isinstance(event, NoteOn) or not event.continues:
            continue

        # Ties retain the original instrument while changing the playback rate.
        if event.voice == note.voice and event.key != key:
            now = _frame_start(event.time, system)
            loop = loop.retuned(now - since, note_pitch(instrument, event.key))
            since, key = now, event.key

    return None if loop is None else (since, loop)


def _unheld_at(player: SequencePlayer, tick: int) -> float:
    with file_values():
        while not player.ended and player.tick < tick:
            player.step()
            player.skip(player.idle_ticks(tick - player.tick))

    return player.unheld_until


def _frame_start(time: float, system: SoundSystem) -> float:

    frame = int(time / system.frame_seconds + FRAME_TOLERANCE)
    # Engines that update voices before sequences start new notes in the following frame.
    if system.updates_voices_first:
        frame += 1

    return frame * system.frame_seconds


def _duration_on_its_own(source: LooseFile | Audio, name: SoundSelector | None) -> Duration:
    if isinstance(source, LooseFile) and source.kind is FileKind.STREAM:
        wave_index(source, name)
        formats = sound_formats(source.family, source.platform)
        timing = formats.stream_timing(source.contents)
        return _timed(timing.sample_count, timing.sample_rate, timing.loop)

    audio = stream_of(source, name).audio
    return _timed(audio.sample_count, audio.sample_rate, audio.loop)


def _timed(sample_count: int, sample_rate: float, loop: tuple[int, int] | None) -> Duration:
    if loop is None:
        return Duration(sample_count / sample_rate)

    start, end = loop[0] / sample_rate, loop[1] / sample_rate
    return Duration(end, (start, end))


def _settled(timed: Duration, loop: NoteLoop | None) -> Duration:
    if loop is None or timed.seconds is None or loop.settled <= loop.end:
        return timed

    end = loop.end_of_pass(0)
    return Duration(end, (end - loop.seconds, end))
