"""Rebuild pasted sounds inside JAudio music and effects categories.

remade() selects sequence translation or rendered replacement audio. JAudio1 effects use their category entry convention
and fixed engine timing. Added banks can be re-encoded to compensate for the target engine's volume response.
Callers must already hold a target history edit.
"""

import math
from dataclasses import dataclass

from pysar_core.codec.audio import Audio
from pysar_core.codec.nitro import scaled
from pysar_core.errors import EditError, UnsupportedError
from pysar_core.kind_changes import playing
from pysar_core.kind_changes.played import PlayedWave
from pysar_core.model import SoundArchive
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.families import played_value
from pysar_core.model.items import Bank as BankItem
from pysar_core.model.items import SequenceSound, Sound, StreamSound, WaveSound, describe
from pysar_core.model.jaiseq_sequences import replace_jaiseq
from pysar_core.pasting import (
    jaudio1_effects,
    jaudio2_copies,
    jaudio_banks,
    jaudio_targets,
    loudness,
    porting,
    sequences,
    streams,
)
from pysar_core.pasting.jaiseq_writing import EffectEntry, wave_code
from pysar_core.pasting.pastings import Pasted, Pasting
from pysar_core.pasting.retiming import largest_shift, retimed
from pysar_core.platform import Family
from pysar_core.rendering.systems import SOUND_SYSTEMS
from pysar_core.sequence.commands import FULL_VOLUME, PAN_CENTER, PAN_RANGE
from pysar_core.sequence.jaiseq import JAUDIO2
from pysar_core.sequence.jaiseq.jaudio1 import JAUDIO1
from pysar_core.sounds.banks import Bank, Instrument
from pysar_core.sounds.programs import single_zone
from pysar_core.sounds.waves import DecodedWaves

ENTRY_LABEL = "start"


LOUDNESS_ROUNDS = 3
GAIN_TOLERANCE_LOG10 = 0.01

NOTED_DECIBELS = 1.0

STEREO_PANS = (-1.0, 1.0)
STEREO = 2


MIN_NOTED_SHIFT_MS = 2
MILLISECONDS_PER_SECOND = 1000
SECONDS_PER_MINUTE = 60

RENDERED = "used rendered audio for {}"
PANNED = "the game controls panning for {} through the SE engine"
SHIFTED = "the SE engine runs at {} ticks per second. Notes in {} shift by up to {} ms"
QUIETER = "playback of {} is {} dB quieter than the source at the target's maximum volume"
MIXED = "{} streams cannot preserve track settings for {}. Mixed its tracks"


def remade(pasting: Pasting, *, exact: bool = False, rendered: bool = False) -> Pasted[Sound]:
    """Build a JAudio sound and report playback differences from its source."""
    notes: list[str] = []
    if issubclass(pasting.new_kind, StreamSound):
        sound: Sound = _stream_sound(pasting, notes, rendered=rendered)
    elif issubclass(pasting.new_kind, SequenceSound):
        sound = _sequence_sound(pasting, notes, exact=exact, rendered=rendered)
    else:
        named = pasting.target.family.display_name
        raise UnsupportedError(f"cannot paste a wave sound into {named}: wave sounds are not supported")

    return Pasted(sound, notes)


def _name(pasting: Pasting) -> str:
    target, old = pasting.target, pasting.old
    name = old.name or sequences.DEFAULT_LABEL
    fresh = type(old)(name=None, file=None, player=None)
    return target.free_name(fresh, name)


def _volume(pasting: Pasting, sound: Sound, gain: float = 1.0) -> int:
    played = played_value(pasting.source, pasting.old, "volume") * gain
    return jaudio_targets.stored_volume(pasting.target, sound, played)


def _sequence_sound(pasting: Pasting, notes: list[str], *, exact: bool, rendered: bool) -> SequenceSound:
    old, target = pasting.old, pasting.target
    name = _name(pasting)
    if isinstance(old, SequenceSound) and not rendered:
        sound = _copied(pasting, name)
        if sound is None:
            sound = _ported(pasting, name, notes, exact=exact)

        if sound is not None:
            return sound

    played: PlayedWave | None = None
    if isinstance(old, WaveSound) and not rendered:
        played = playing.played_wave(pasting.source, old, pasting.directory)
        if played is not None and played.filtered:
            played = None

    if played is None:
        rate = SOUND_SYSTEMS[target.family].output_rate
        played = playing.rendered(pasting.source, old, pasting.directory, sample_rate=rate)
        notes.append(RENDERED.format(describe(old)))

    return _wave_sequence(pasting, name, played, notes)


def _copied(pasting: Pasting, name: str) -> SequenceSound | None:
    old, target = pasting.old, pasting.target
    if not jaudio2_copies.copies(pasting.source, target):
        return None

    assert isinstance(old, SequenceSound)
    port = jaudio2_copies.copied(pasting.source, old, target)
    if port is None:
        return None

    jaudio2_copies.add_copies(target, port, _bank_name(target, name))
    sound = jaudio_targets.add_sequence(target, pasting.player, name, port.sequence, port.label)

    target.set(sound, volume=old.volume)
    return sound


def _ported(pasting: Pasting, name: str, notes: list[str], *, exact: bool) -> SequenceSound | None:
    old, target = pasting.old, pasting.target
    assert isinstance(old, SequenceSound)
    entry = jaudio1_effects.entry_of(target, pasting.player)
    if entry is not None:
        return _ported_effect(pasting, entry, notes, exact=exact)

    bank_name = _bank_name(target, name)
    numbers = jaudio_targets.free_numbers(target)
    wave_file = jaudio_targets.wave_file_name(target, bank_name)
    port = porting.ported_to_jaiseq(
        pasting.source,
        old,
        target.family,
        ENTRY_LABEL,
        (numbers.bank, numbers.system),
        wave_file,
        bank_version=jaudio_targets.bank_version(target),
    )
    if port is None or (exact and port.notes):
        return None

    added = jaudio_targets.add_bank(target, bank_name, port.files)
    sound = jaudio_targets.add_sequence(target, pasting.player, name, port.sequence, port.label)
    target.set(sound, volume=_volume(pasting, sound))
    written = _Written(port.bank, numbers, wave_file)
    _as_loud(pasting, sound, added, written, notes)
    notes += port.notes
    return sound


def _ported_effect(pasting: Pasting, entry: EffectEntry, notes: list[str], *, exact: bool) -> SequenceSound | None:
    old, target = pasting.old, pasting.target
    assert isinstance(old, SequenceSound)
    score = porting.transcribed(pasting.source, old)
    if score is None:
        return None

    try:
        with target.history.edit(f"Port {describe(old)}"):
            sound = jaudio_targets.add_effect(target, pasting.player)
            rate = jaudio1_effects.rate_of(target, sound)
            if rate is None:
                raise _Unlike

            timed = retimed(score, *rate)
            bank_name = _bank_name(target, sound.name or "")
            numbers = jaudio_targets.free_numbers(target)
            wave_file = jaudio_targets.wave_file_name(target, bank_name)
            port = porting.jaiseq_port(
                pasting.source,
                old,
                timed,
                target.family,
                ENTRY_LABEL,
                (numbers.bank, numbers.system),
                wave_file,
                effect=entry,
                bank_version=jaudio_targets.bank_version(target),
            )
            if port is None or (exact and port.notes):
                raise _Unlike

            added = jaudio_targets.add_bank(target, bank_name, port.files)
            replace_jaiseq(target, sound, port.sequence, port.label)
            if not jaudio1_effects.plays(target, sound, timed, port):
                raise _Unlike
    except _Unlike:
        return None

    target.set(sound, volume=_volume(pasting, sound))
    _as_loud(pasting, sound, added, _Written(port.bank, numbers, wave_file), notes)
    if jaudio1_effects.sets_game_settings(score):
        notes.append(PANNED.format(describe(old)))

    shift = largest_shift(score, *rate)
    if shift * MILLISECONDS_PER_SECOND >= MIN_NOTED_SHIFT_MS:
        ticks = round(rate[0] * rate[1] / SECONDS_PER_MINUTE)
        milliseconds = round(shift * MILLISECONDS_PER_SECOND)
        notes.append(SHIFTED.format(ticks, describe(old), milliseconds))

    notes += port.notes
    return sound


class _Unlike(Exception):
    """Roll back an effect conversion that the target SE engine cannot play."""


def _wave_sequence(pasting: Pasting, name: str, played: PlayedWave, notes: list[str]) -> SequenceSound:
    target = pasting.target
    audio = played.audio
    channels = [Audio([samples], audio.sample_rate, audio.loop) for samples in audio.channels]
    pans = [(played.pan - PAN_CENTER) / PAN_RANGE]
    if len(channels) == STEREO:
        pans = list(STEREO_PANS)
    elif len(channels) > STEREO:
        channels = [playing.mixed_down(audio)]

    attack, hold, decay, sustain, release = played.envelope
    instruments = [
        Instrument(
            index,
            attack=attack,
            hold=hold,
            decay=decay,
            sustain=sustain,
            release=release,
            tune=played.pitch,
            volume=FULL_VOLUME,
        )
        for index in range(len(channels))
    ]
    bank = Bank([single_zone(each) for each in instruments], DecodedWaves(channels))
    bank_name = _bank_name(target, name)
    numbers = jaudio_targets.free_numbers(target)
    wave_file = jaudio_targets.wave_file_name(target, bank_name)
    files = jaudio_banks.written(
        bank, target.family, numbers.bank, numbers.system, wave_file, version=jaudio_targets.bank_version(target)
    )
    notes += files.warnings
    dialect = JAUDIO1 if target.family is Family.JAUDIO1 else JAUDIO2
    entry = jaudio1_effects.entry_of(target, pasting.player)
    code = wave_code(dialect, ENTRY_LABEL, numbers.bank, list(enumerate(pans)), effect=entry)
    added = jaudio_targets.add_bank(target, bank_name, files)
    sound = jaudio_targets.add_sequence(target, pasting.player, name, code, ENTRY_LABEL)
    target.set(sound, volume=_volume(pasting, sound, played.gain))
    _as_loud(pasting, sound, added, _Written(bank, numbers, wave_file), notes)
    return sound


@dataclass(frozen=True, slots=True)
class _Written:
    bank: Bank
    numbers: jaudio_targets.BankNumbers
    wave_file: str


def _as_loud(pasting: Pasting, sound: Sound, added: BankItem, written: _Written, notes: list[str]) -> None:
    target = pasting.target
    if added.file is None:
        return

    total = 1.0
    last: float | None = None
    for _ in range(LOUDNESS_ROUNDS):
        factor = loudness.gain(pasting.source, pasting.old, target, sound, pasting.directory)
        if factor is None:
            return

        if last is not None and abs(math.log10(factor / last)) < GAIN_TOLERANCE_LOG10:
            break

        last = factor
        total *= factor
        numbers = written.numbers
        files = jaudio_banks.written(
            written.bank,
            target.family,
            numbers.bank,
            numbers.system,
            written.wave_file,
            gain=total,
            version=jaudio_targets.bank_version(target),
        )
        target.replace_file_data(added.file, files.bank)

    decibels = 0.0 if last is None else loudness.DECIBELS_PER_AMPLITUDE * math.log10(last)
    if decibels >= NOTED_DECIBELS:
        notes.append(QUIETER.format(describe(sound), round(decibels, 1)))


def _bank_name(target: SoundArchive, name: str) -> str:
    if target.family is Family.JAUDIO1:
        return f"BANK_{jaudio_targets.free_numbers(target).bank}"

    return target.free_name(BankItem(None, None), f"BANK_{name}")


def _stream_sound(pasting: Pasting, notes: list[str], *, rendered: bool) -> StreamSound:
    old, target = pasting.old, pasting.target
    name = _name(pasting)
    audio = None
    gain = 1.0
    if isinstance(old, StreamSound) and not rendered and pasting.stream_tracks is None:
        played = streams.played_stream(pasting.source, old, pasting.directory)
        audio = _stream_audio(target, old, played)
        if audio is None:
            notes.append(MIXED.format(target.family.display_name, describe(old)))

    if audio is None:
        rate = SOUND_SYSTEMS[target.family].output_rate
        rendering = playing.rendered(
            pasting.source, old, pasting.directory, sample_rate=rate, tracks=pasting.stream_tracks
        )
        audio, gain = rendering.audio, rendering.gain
        if not isinstance(old, StreamSound):
            notes.append(RENDERED.format(describe(old)))

    audio = _for_family(target, audio)
    try:
        sound = jaudio_targets.add_stream(
            target, pasting.player, name, audio, sample_format=pasting.encoding.sample_format
        )
    except ValueError as err:
        raise EditError(f"cannot encode sound {old.name!r} as a {target.family.display_name} stream") from err

    target.set(sound, volume=_volume(pasting, sound, gain))
    factor = loudness.gain(pasting.source, old, target, sound, pasting.directory)
    if factor is not None:
        louder = round(sound.volume * factor)
        highest = jaudio_targets.max_volume(target)
        target.set(sound, volume=min(max(louder, 0), highest))

    return sound


def _stream_audio(target: SoundArchive, old: StreamSound, played: streams.PlayedStream) -> Audio | None:
    stream = played.stream
    audio = stream.audio
    tracks = [track for number, track in enumerate(stream.tracks) if old.track_flags >> number & 1]
    plain = all(
        track.volume <= FULL_VOLUME
        and track.pan == PAN_CENTER
        and not streams.filtered(track)
        and len(track.channels) <= STEREO
        for track in tracks
    )
    channels = [channel for track in tracks for channel in track.channels]
    pairs = all(len(track.channels) == STEREO for track in tracks)
    if not plain or not tracks or not (pairs or len(channels) == 1):
        return None

    if len(channels) > capabilities_of(target).stream_channels:
        return None

    kept = []
    for track in tracks:
        for channel in track.channels:
            samples = audio.channels[channel]
            if track.volume != FULL_VOLUME:
                samples = scaled(samples, track.volume, FULL_VOLUME)

            kept.append(samples)

    rate = round(audio.sample_rate * played.pitch)
    return Audio(kept, rate, audio.loop)


def _for_family(target: SoundArchive, audio: Audio) -> Audio:
    if target.family is not Family.JAUDIO1 or audio.channel_count == STEREO:
        return audio

    if audio.channel_count == 1:
        return Audio([audio.channels[0], audio.channels[0]], audio.sample_rate, audio.loop)

    mono = playing.mixed_down(audio).channels[0]
    return Audio([mono, mono], audio.sample_rate, audio.loop)
