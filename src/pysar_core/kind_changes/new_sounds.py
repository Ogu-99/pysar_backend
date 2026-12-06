"""Build replacement sound files from prepared wave data.

The kind-specific builders return a NewSound for the caller to place in an archive. They reuse stored wave data when
possible. Sequence replacements play one instrument at its original key. Callers must already hold a history edit.
"""

import re
from dataclasses import dataclass, field, replace
from typing import Any

from pysar_core.codec import nitro as ds_audio
from pysar_core.codec.audio import Audio
from pysar_core.convert.encoding import SampleFormat, encode_file
from pysar_core.errors import EditError, UnsupportedError, WriteError
from pysar_core.formats import FileKind
from pysar_core.formats.nw import wsd
from pysar_core.formats.nw.notes import AdshrCurve
from pysar_core.formats.nw.wsd import WaveSoundInfoOption
from pysar_core.formats.nw4r import beta, rwsd
from pysar_core.formats.nw4r.rwsd import NoteInfo, WsdInfo
from pysar_core.kind_changes.played import FULL_ENVELOPE, PlayedWave
from pysar_core.model import SoundArchive, bank_edits, sequence_files, wave_contents
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.families import plays
from pysar_core.model.files import SoundFile, WaveArchive
from pysar_core.model.items import Bank, GroupFile, SequenceSound, Sound, StreamSound, WaveSound, describe
from pysar_core.model.new_files import new_wave_archive, new_wave_sound_data
from pysar_core.model.players import fitting_player
from pysar_core.model.stream_edits import STREAM_FOLDER, stored_stream_file, stream_file_data
from pysar_core.model.wave_sound_edits import single_note_entry
from pysar_core.platform import Family
from pysar_core.sequence.commands import FULL_VOLUME, MIDDLE_C, PAN_CENTER
from pysar_core.sequence.tracks import MAX_ENVELOPE, MAX_VELOCITY
from pysar_core.sounds import Instrument, nw4r
from pysar_core.sounds.programs import single_zone

MONO = 1
STEREO = 2


FULL_LEFT = 0
INSTRUMENT_FULL_LEFT = 1

DEFAULT_LABEL = "SEQ"
LABEL_PATTERN = re.compile(r"[A-Za-z_]\w*")

FORCED_LABEL = "::"


# Zero-length SEQ notes play until their wave ends or the sound is stopped.
SUSTAINED_NOTE_LENGTH = 0

DEFAULT_PROGRAM = 0

FX_SEND_COMMANDS = ("fxsend_a", "fxsend_b", "fxsend_c")


@dataclass(frozen=True, slots=True)
class Encoding:
    """Choose sample encoding and the destination for a new stream.

    Args:
        stream_path: Relative path inside the archive's folder. None uses the sound name in its stream folder.
    """

    sample_format: int = SampleFormat.DSP_ADPCM.code
    stream_path: str | None = None


@dataclass(frozen=True, slots=True)
class _PlacedWave:
    wave_archive: WaveArchive
    index: int
    new_items: list[GroupFile]
    notes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class NewSound:
    """Collect a replacement sound and files created while building it.

    Args:
        files: Files that need the source sound's group placement.
        stream: Encoded stream bytes used to refresh metadata after insertion.
        notes: Playback differences for the caller to report.
    """

    sound: Sound
    files: list[GroupFile] = field(default_factory=list)
    stream: bytes | None = None
    notes: list[str] = field(default_factory=list)


def fits(archive: SoundArchive, kind: type[Sound], played: PlayedWave) -> bool:
    """Check whether the target kind can preserve the prepared wave's playback settings."""
    if played.audio.channel_count > wave_channels(archive, kind):
        return False

    if kind is WaveSound:
        return _wave_sound_fits(archive, played)

    if kind is StreamSound:
        return _stream_sound_fits(archive, played)

    return _sequence_sound_fits(archive, played)


def wave_channels(archive: SoundArchive, kind: type[Sound]) -> int:
    """Return the channel limit for this target kind.

    A stream takes as many channels as its console plays and keeps them in
    stereo tracks. Early Wii beta banks and wave sounds require mono waves.
    """
    if kind is StreamSound:
        return capabilities_of(archive).stream_channels

    if archive.family is not Family.NW4R:
        return STEREO

    file_kind = FileKind.WAVE_SOUND if kind is WaveSound else FileKind.BANK
    version = archive.target.version(file_kind)
    return STEREO if beta.WAVE_CHANNELS.available_in(version) else MONO


def wave_sound(
    archive: SoundArchive, old: Sound, played: PlayedWave, settings: dict[str, Any], encoding: Encoding
) -> NewSound:
    """Create wave-sound data and copy playback settings into its new entry."""
    file = new_wave_sound_data(archive)
    placed = _placed_wave(archive, old, played, file.wave_archive, encoding)
    entry = single_note_entry(archive, file, placed.wave_archive, placed.index)
    if isinstance(entry, rwsd.Wsd):
        buses = capabilities_of(archive).aux_buses
        _play_on_wii(entry, played, placed.index, buses)
    else:
        _play_on_newer(entry, played)

    number = wave_contents.add_wave_sound_entry(archive, file, entry)
    sound = WaveSound(**settings, file=file, index=number, **_priorities(old))
    return NewSound(sound, [file, *placed.new_items], notes=placed.notes)


def _wave_sound_fits(archive: SoundArchive, played: PlayedWave) -> bool:
    version = archive.target.version(FileKind.WAVE_SOUND)
    if archive.family is not Family.NW4R:
        return not played.filtered or wsd.FILTERS.available_in(version)

    if played.filtered:
        return False

    neutral = played.pitch == 1 and played.pan == PAN_CENTER
    if not rwsd.NOTE_PARAMS.available_in(version) and not neutral:
        return False

    if not rwsd.SENDS.available_in(version) and played.main_send != FULL_VOLUME:
        return False

    details = rwsd.ENTRY_DETAILS.available_in(version)
    return details or played.envelope == FULL_ENVELOPE


def _play_on_wii(entry: rwsd.Wsd, played: PlayedWave, index: int, buses: int) -> None:
    attack, hold, decay, sustain, release = played.envelope
    fx_send_a, fx_send_b, fx_send_c = _sends(played, buses)
    entry.info = WsdInfo(
        pitch=played.pitch,
        pan=played.pan,
        surround_pan=played.surround_pan,
        fx_send_a=fx_send_a,
        fx_send_b=fx_send_b,
        fx_send_c=fx_send_c,
        main_send=played.main_send,
    )
    note = NoteInfo(index, attack=attack, decay=decay, sustain=sustain, release=release, hold=hold)
    entry.notes = [note]


def _play_on_newer(entry: wsd.WaveSound, played: PlayedWave) -> None:
    attack, hold, decay, sustain, release = played.envelope
    info = entry.info
    info.pan = played.pan
    info.surround_pan = played.surround_pan
    info.pitch = played.pitch
    info.main_send = played.main_send
    info.fx_send = _sends(played, len(info.fx_send))

    # Stored ADSHR fields put hold after sustain.
    info.adshr_curve = AdshrCurve(attack, decay, sustain, hold, release)
    if played.filtered:
        info.lpf_freq = played.lpf_freq
        info.biquad_type = played.biquad_type
        info.biquad_value = played.biquad_value
        info.options = info.options | {WaveSoundInfoOption.FILTER}


def stream_sound(
    archive: SoundArchive, old: Sound, played: PlayedWave, settings: dict[str, Any], encoding: Encoding
) -> NewSound:
    """Encode a stream and select a compatible stream player.

    DS streams are stored inside the archive. Other targets use an external file.
    """
    audio = played.audio
    if played.pitch != 1:
        sample_rate = round(audio.sample_rate * played.pitch)
        audio = Audio(audio.channels, sample_rate, audio.loop)

    data = stream_file_data(archive, audio, encoding.sample_format)
    path = encoding.stream_path or stream_path(archive, old)
    file = stored_stream_file(archive, data, path)
    archive.add(file)
    player = settings.get("player")
    channels = audio.channel_count
    settings["player"] = fitting_player(archive, StreamSound, player, channels)
    sends: dict[str, Any] = {}
    if played.main_send != FULL_VOLUME:
        sends["main_send"] = played.main_send

    if plays(archive, StreamSound, "fx_sends"):
        buses = capabilities_of(archive).aux_buses
        sends["fx_sends"] = _sends(played, buses)

    sound = StreamSound(**settings, file=file, **sends)
    return NewSound(sound, stream=data)


def _stream_sound_fits(archive: SoundArchive, played: PlayedWave) -> bool:

    attack, _, _, sustain, _ = played.envelope
    full = attack == MAX_ENVELOPE and sustain == MAX_ENVELOPE
    if not full or played.pan != PAN_CENTER or played.filtered:
        return False

    sent = played.main_send == FULL_VOLUME
    return sent or plays(archive, StreamSound, "main_send")


def stream_path(archive: SoundArchive, old: Sound) -> str:
    """Choose an unused relative stream filename from the sound name.

    Separators and control characters in sound names become underscores. Existing archive and disk files are checked.
    """
    extension = FileKind.STREAM.extension(archive.family)
    name = re.sub(r"[/\\\x00-\x1f]", "_", old.name or DEFAULT_LABEL)
    taken = {file.external_path for file in archive.files if file.is_external}
    folder = archive.directory
    number = 1
    path = f"{STREAM_FOLDER}/{name}{extension}"
    while path in taken or (folder is not None and (folder / path).exists()):
        number += 1
        path = f"{STREAM_FOLDER}/{name}_{number}{extension}"

    return path


def sequence_sound(
    archive: SoundArchive, old: Sound, played: PlayedWave, settings: dict[str, Any], encoding: Encoding
) -> NewSound:
    """Build a sequence that plays one new instrument at full velocity.

    DS instruments cannot store tuning. Their sample rate carries the prepared pitch instead.
    """
    if archive.family is Family.NITRO and played.pitch != 1:
        audio = played.audio
        rate = round(audio.sample_rate * played.pitch)
        tuned = Audio(audio.channels, rate, audio.loop)
        played = replace(played, audio=tuned, stored=None, wave_file=None, pitch=1.0)

    player = settings.get("player")
    settings["player"] = fitting_player(archive, SequenceSound, player)
    bank = bank_edits.add_bank(archive, _bank_name(archive, old))
    if bank.file is None:
        raise EditError(f"cannot create an instrument in {describe(bank)}: no bank file")

    placed = _placed_wave(archive, old, played, bank.file.wave_archive, encoding)
    wave_archive, index = placed.wave_archive, placed.index
    wave = bank_edits.instrument_wave(archive, bank, wave_archive, index)
    instrument = _instrument(played, wave)
    bank_edits.set_program(archive, bank, DEFAULT_PROGRAM, single_zone(instrument))

    label = old.name if old.name and LABEL_PATTERN.fullmatch(old.name) else DEFAULT_LABEL
    sequence = sequence_files.mml_sequence(archive, _mml(archive, played, label))
    data, label = sequence_files.sequence_file_data(archive, sequence, label)
    file = SoundFile(data)
    archive.add(file)
    start_offset, track_flags = sequence_files.label_start(archive, file, label)
    sound = SequenceSound(
        **settings, file=file, banks=[bank], start_offset=start_offset, track_flags=track_flags, **_priorities(old)
    )
    files: list[GroupFile] = [file, bank.file, *placed.new_items]
    return NewSound(sound, files, notes=placed.notes)


def _bank_name(archive: SoundArchive, old: Sound) -> str | None:
    if old.name is None:
        return None

    return archive.free_name(Bank(None, None), f"BANK_{old.name}")


def _sequence_sound_fits(archive: SoundArchive, played: PlayedWave) -> bool:
    family = archive.family
    if family is Family.NITRO:
        sent = played.main_send == FULL_VOLUME
        return not played.filtered and sent and not played.surround_pan

    if family is not Family.NW4R:
        return True

    program = single_zone(_instrument(played, 0))
    try:
        nw4r.program_region(program, archive.target.version(FileKind.BANK))
    except WriteError:
        return False

    return True


def _instrument(played: PlayedWave, wave: int) -> Instrument:
    attack, hold, decay, sustain, release = played.envelope
    pan = INSTRUMENT_FULL_LEFT if played.pan == FULL_LEFT else played.pan
    return Instrument(
        wave,
        attack=attack,
        hold=hold,
        decay=decay,
        sustain=sustain,
        release=release,
        original_key=MIDDLE_C,
        tune=played.pitch,
        pan=pan,
    )


def _mml(archive: SoundArchive, played: PlayedWave, label: str) -> str:

    # Leading underscores make MML labels local unless explicitly forced public.
    declared = f"{FORCED_LABEL}{label}" if label.startswith("_") else label
    lines = [f"{declared}:"]
    if played.filtered:
        lines += [
            f"lpf_cutoff {played.lpf_freq}",
            f"biquad_type {played.biquad_type}",
            f"biquad_value {played.biquad_value}",
        ]

    if played.main_send != FULL_VOLUME:
        lines.append(f"mainsend {played.main_send}")

    buses = capabilities_of(archive).aux_buses
    for command, send in zip(FX_SEND_COMMANDS[:buses], played.fx_sends, strict=False):
        if send:
            lines.append(f"{command} {send}")

    if played.surround_pan:
        lines.append(f"surround_pan {played.surround_pan}")

    lines += [f"n{MIDDLE_C} {MAX_VELOCITY}, {SUSTAINED_NOTE_LENGTH}", "fin"]
    return "\n".join(lines)


def _placed_wave(
    archive: SoundArchive, old: Sound, played: PlayedWave, own: WaveArchive | None, encoding: Encoding
) -> _PlacedWave:
    stored = played.stored
    if stored is not None and own is None:
        return _PlacedWave(stored.wave_archive, stored.index, [])

    notes: list[str] = []
    if stored is not None:
        data = wave_contents.waves(archive, stored.wave_archive)[stored.index]
    elif played.wave_file is not None:
        data = played.wave_file
    else:
        audio = _fitting_audio(archive, old, played, encoding, notes)
        data = _wave_data(archive, audio, encoding.sample_format)

    if own is not None:
        return _PlacedWave(own, wave_contents.add_wave(archive, own, data), [], notes)

    wave_archive = new_wave_archive(archive)
    index = wave_contents.add_wave(archive, wave_archive, data)
    return _PlacedWave(wave_archive, index, [wave_archive], notes)


def _fitting_audio(
    archive: SoundArchive, old: Sound, played: PlayedWave, encoding: Encoding, notes: list[str]
) -> Audio:
    audio = played.audio
    if archive.family is not Family.NITRO:
        return audio

    if audio.channel_count > 1:
        notes.append(f"{describe(old)} plays in mono because DS waves store one channel")

    try:
        fitted = ds_audio.fitted(audio, encoding.sample_format)
    except UnsupportedError as err:
        raise UnsupportedError(
            f"cannot fit {describe(old)} in a DS wave at {ds_audio.LOWEST_FITTING_RATE} Hz. Paste it as a stream sound"
        ) from err

    if fitted is not audio:
        notes.append(f"wave for {describe(old)} uses {fitted.sample_rate} Hz to fit the DS wave limits")

    return fitted


def _wave_data(archive: SoundArchive, audio: Audio, sample_format: int) -> bytes:
    return encode_file(
        audio, FileKind.WAVE, archive.target, sample_format=sample_format, version=archive.target.version(FileKind.WAVE)
    )


def _sends(played: PlayedWave, buses: int) -> list[int]:
    sends = list(played.fx_sends[:buses])
    return sends + [0] * (buses - len(sends))


def _priorities(old: Sound) -> dict[str, Any]:
    if not isinstance(old, SequenceSound | WaveSound):
        return {}

    return {"channel_priority": old.channel_priority, "release_priority_fix": old.release_priority_fix}
