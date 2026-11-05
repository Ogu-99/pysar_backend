"""Recognize SEQ sound effects that can reuse one unchanged wave.

single_note() requires one immediate note with fixed playback settings. It converts the instrument and track settings
into wave-sound settings using the renderer's pitch and gain rules. Other sounds need rendering.
"""

from dataclasses import dataclass

from pysar_core.codec.audio import Audio
from pysar_core.formats.nw.bnk import INTERPOLATION_POLYPHASE
from pysar_core.kind_changes.panning import sound_panning
from pysar_core.kind_changes.played import PlayedWave, StoredWave
from pysar_core.model import SoundArchive, sources
from pysar_core.model.items import SequenceSound
from pysar_core.playback.sequences import banks_of, sequence_player
from pysar_core.rendering.instruments import Banks, Instruments, note_envelope
from pysar_core.sequence.commands import FULL_VOLUME, PAN_CENTER
from pysar_core.sequence.events import (
    Event,
    NoteOff,
    NoteOn,
    PlayerChange,
    PlayerParameter,
    TrackChange,
    TrackParameter,
)
from pysar_core.sequence.player import Player
from pysar_core.sequence.playing import DEFAULT_MAX_TICKS
from pysar_core.sequence.tracks import MAX_VELOCITY
from pysar_core.sounds import Instrument

PITCH_STEPS = 256
BEND_FULL = 128
SEMITONES_PER_OCTAVE = 12


PAN_STEPS = 63
FULL_LEFT = 0

FX_SENDS = (TrackParameter.FX_SEND_A, TrackParameter.FX_SEND_B, TrackParameter.FX_SEND_C)


TrackValues = dict[tuple[TrackParameter, int], int]


@dataclass(frozen=True, slots=True)
class _Note:
    event: NoteOn
    instruments: Instruments
    parameters: TrackValues
    main_volume: int
    released: float | None
    changed: float | None


def single_note(archive: SoundArchive, sound: SequenceSound) -> PlayedWave | None:
    """Extract a reusable note wave or return None when the sequence needs rendering."""
    note = _only_note(archive, sound)
    if note is None:
        return None

    event = note.event
    instrument = note.instruments.find(event.program, event.key, event.velocity)

    # Wave sounds use the default polyphase interpolation. Other instrument modes need rendering.
    if instrument is None or instrument.interpolation != INTERPOLATION_POLYPHASE:
        return None

    audio = note.instruments.wave(instrument.wave)
    values = note.parameters
    pitch = _pitch(event.key, instrument, values)
    pan = _pan(instrument, event, values, audio.channel_count)
    if pitch <= 0 or pan is None or not _plays_unchanged(audio, pitch, note):
        return None

    bank = sound.banks[event.bank]
    if bank is None:
        return None

    stored = StoredWave(*sources.instrument_wave_of(archive, bank, instrument.wave))
    return PlayedWave(
        audio,
        stored,
        pitch=pitch,
        gain=_gain(instrument, event, values, note.main_volume),
        pan=pan,
        surround_pan=values[TrackParameter.SURROUND_PAN, 0],
        envelope=note_envelope(event, instrument),
        lpf_freq=values[TrackParameter.LPF_CUTOFF, 0],
        biquad_type=values[TrackParameter.BIQUAD_TYPE, 0],
        biquad_value=values[TrackParameter.BIQUAD_VALUE, 0],
        main_send=values[TrackParameter.MAIN_SEND, 0],
        fx_sends=tuple(values[send, 0] for send in FX_SENDS),
        panning=sound_panning(archive, sound),
    )


def first_note_sends(archive: SoundArchive, sound: SequenceSound) -> tuple[int, ...]:
    """Read effect sends from the first SEQ note's track.

    Return an empty tuple for sequences without notes and for other sequence languages.
    """
    played = _player(archive, sound)
    if played is None:
        return ()

    player, _ = played
    while not player.ended and player.tick < DEFAULT_MAX_TICKS:
        for event in player.step():
            if isinstance(event, NoteOn):
                track = player.tracks[event.track]
                if track is None:
                    return ()

                values = track.current_parameters()
                return tuple(values[send, 0] for send in FX_SENDS)

    return ()


def _player(archive: SoundArchive, sound: SequenceSound) -> tuple[Player, Banks] | None:
    banks = banks_of(archive, sound)
    player = sequence_player(archive, sound, voices=banks)
    return (player, banks) if isinstance(player, Player) else None


def _only_note(archive: SoundArchive, sound: SequenceSound) -> _Note | None:
    played = _player(archive, sound)
    if played is None:
        return None

    player, banks = played
    note: NoteOn | None = None
    started: tuple[TrackValues, int] | None = None
    released = changed = None
    while not player.ended and player.tick < DEFAULT_MAX_TICKS:
        for event in player.step():
            if isinstance(event, NoteOn):
                if note is not None or not _starts_plainly(event):
                    return None

                note = event
            elif note is None:
                continue
            elif isinstance(event, NoteOff):
                if released is None:
                    released = event.time
            elif changed is None and _changes_note(event, note):
                changed = event.time

        if note is not None and started is None:
            started = _track_at_start(player, note)
            if started is None:
                return None

        if player.loop is not None:
            return None

    instruments = banks.bank(note.bank) if note is not None else None
    if note is None or started is None or instruments is None:
        return None

    if changed is None and player.moving:
        changed = player.time

    return _Note(note, instruments, *started, released, changed)


def _track_at_start(player: Player, note: NoteOn) -> tuple[TrackValues, int] | None:
    track = player.tracks[note.track]
    if track is None:
        return None

    parameters = track.current_parameters()
    lfos = range(len(track.lfos))
    if any(parameters[TrackParameter.MOD_DEPTH, lfo] for lfo in lfos):
        return None

    return parameters, player.main_volume


def _starts_plainly(note: NoteOn) -> bool:
    return note.tick == 0 and not note.continues and note.sweep is None


def _changes_note(event: Event, note: NoteOn) -> bool:
    if event.tick == note.tick:
        return False

    if isinstance(event, TrackChange):
        return event.track == note.track

    if isinstance(event, PlayerChange):
        return event.parameter is PlayerParameter.MAIN_VOLUME

    return False


def _pitch(key: int, instrument: Instrument, values: TrackValues) -> float:
    bend = values[TrackParameter.PITCH_BEND, 0] / BEND_FULL
    bent = bend * values[TrackParameter.BEND_RANGE, 0]
    semitones = key - instrument.original_key + bent

    # Match the engine's pitch quantization toward zero.
    steps = int(semitones * PITCH_STEPS)
    return 2 ** (steps / PITCH_STEPS / SEMITONES_PER_OCTAVE) * instrument.tune


def _gain(instrument: Instrument, note: NoteOn, values: TrackValues, main_volume: int) -> float:
    # Track and sequence volumes use squared response. Instrument volume is linear.
    velocity = _squared(note.velocity / MAX_VELOCITY)
    track = _squared(values[TrackParameter.VOLUME, 0] / FULL_VOLUME)
    track *= _squared(values[TrackParameter.VOLUME2, 0] / FULL_VOLUME)
    sequence = _squared(main_volume / FULL_VOLUME)
    return velocity * instrument.volume / FULL_VOLUME * track * sequence


def _squared(share: float) -> float:
    return share * share


def _pan(instrument: Instrument, note: NoteOn, values: TrackValues, channels: int) -> int | None:
    track = max(-PAN_STEPS, min(values[TrackParameter.PAN, 0], PAN_STEPS))
    steps = instrument.pan - PAN_CENTER + note.initial_pan + track
    if abs(steps) > PAN_STEPS:
        if channels > 1:
            return None

        steps = max(-PAN_STEPS, min(steps, PAN_STEPS))

    return FULL_LEFT if steps == -PAN_STEPS else PAN_CENTER + steps


def _plays_unchanged(audio: Audio, pitch: float, note: _Note) -> bool:
    times = [time for time in (note.released, note.changed) if time is not None]
    if not times:
        return True

    if audio.loop is not None:
        return False

    return min(times) >= audio.sample_count / (audio.sample_rate * pitch)
