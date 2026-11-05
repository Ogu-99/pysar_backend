"""Adapt JAudio2 resources to playable sounds and editable banks.

The sound registry selects this adapter for Family.JAUDIO2. It uses JAudio2 sequence and instrument behavior even when
an IBNK uses version 0. JAudio1 reuses the AW wave readers because both generations share the sample container.
"""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from pysar_core.binary import Buffer
from pysar_core.codec import afc
from pysar_core.codec.audio import Audio
from pysar_core.errors import UnsupportedError
from pysar_core.formats.jaudio import aw, bms, bsc, ibnk, ibnk0, strm, wsys
from pysar_core.formats.support import Target
from pysar_core.platform import Family, Platform
from pysar_core.sequence import jaiseq
from pysar_core.sequence.languages import AnySequence
from pysar_core.sounds import jaudio2_banks, jaudio2_writing
from pysar_core.sounds.banks import Area, Bank, BankFiles, Instrument, Program, ProgramKind
from pysar_core.sounds.jaudio2_banks import WaveSystemData, WaveSystemWaves, played_samples
from pysar_core.sounds.streams import Stream, StreamLayout, StreamTiming, StreamTrack, stereo_pairs
from pysar_core.sounds.wave_sounds import WaveSoundData
from pysar_core.sounds.waves import DSP_ADPCM, WaveReference, Waves

NOT_SEQUENCES = "Only BMS files and the SE collection hold JAudio2's sequences."
NO_WAVE_SOUNDS = "JAudio2 has no wave sounds."
NO_WAVE_FILES = "JAudio waves are stored in the .aw files of their banks."
LOOSE_WAVES = "Reading .aw waves requires the bank's wave system to describe them."


# The banks JAudio2 plays, of either version (formats/jaudio/ibnks.py).
BANKS = (ibnk.Ibnk, ibnk0.Ibnk0)


@dataclass(frozen=True, slots=True)
class AwWave:
    record: wsys.Wave
    data: Buffer


#
# Banks
#


def waves_of(contents: Any, stored: Any) -> Waves:
    if not isinstance(contents, BANKS) or not isinstance(stored, WaveSystemData):
        raise TypeError("JAudio2 banks require an IBNK and its wave-system data.")

    return WaveSystemWaves(stored.system, stored.groups)


def wave_references(contents: object) -> Sequence[WaveReference]:
    return []


def named_wave_archive(reference: WaveReference) -> int | None:
    return None


def bank_instruments(contents: object) -> list[Any] | None:
    if not isinstance(contents, BANKS):
        return None

    programs: list[Any] = contents.programs
    return programs


def bank_of(bank: Any, waves: Waves) -> Bank:
    if not isinstance(waves, WaveSystemWaves):
        raise TypeError("JAudio2 banks require the waves of their wave system.")

    return jaudio2_banks.bank_of(bank, waves)


def stored_region(program: Program | None, bank: Any, contents: Any, kind: ProgramKind | None = None) -> Any:
    if isinstance(contents, ibnk0.Ibnk0):
        # Like Mario Kart: Double Dash!!'s, whose banks take SoundFonts whole
        raise UnsupportedError("Programs of banks of version 0 aren't stored one by one yet.")

    if not isinstance(contents, ibnk.Ibnk):
        raise TypeError("JAudio2's programs are stored in IBNKs.")

    def wave_of(instrument: Instrument) -> jaudio2_writing.PlayedWave | None:
        if isinstance(bank, WaveSystemWaves):
            if bank.location(instrument.wave) is None:
                return None

            base_key = bank.record(instrument.wave).base_key
            return jaudio2_writing.PlayedWave(instrument.wave, base_key)

        return jaudio2_writing.PlayedWave(instrument.wave, instrument.original_key)

    builder = jaudio2_writing.IbnkBuilder(contents, wave_of)
    return builder.program(program, kind)


def program_kind(contents: Any, number: int) -> ProgramKind | None:
    if not isinstance(contents, BANKS) or not 0 <= number < len(contents.programs):
        return None

    program = contents.programs[number]
    if isinstance(program, ibnk.DrumSet | ibnk0.DrumSet):
        return ProgramKind.DRUM_SET

    return None if program is None else jaudio2_banks.instrument_kind(program)


def zone_areas(contents: Any, number: int) -> list[Area]:
    if not isinstance(contents, BANKS) or not 0 <= number < len(contents.programs):
        return []

    program = contents.programs[number]
    areas = []
    if isinstance(program, ibnk.Instrument | ibnk0.Instrument):
        key_regions = [(each.key, each.velocities) for each in program.key_regions]
        for keys, velocities in jaudio2_banks.region_spans(key_regions):
            areas += _areas(keys, velocities)
    elif isinstance(program, ibnk.DrumSet | ibnk0.DrumSet):
        for key, sound in enumerate(program.keys):
            if sound is not None:
                areas += _areas(range(key, key + 1), sound.velocities)

    return areas


def _areas(keys: range, regions: Sequence[ibnk.VelocityRegion]) -> list[Area]:
    spans = jaudio2_banks.region_spans((each.velocity, each) for each in regions)
    return [(keys, velocities) for velocities, region in spans if region.wave_id != jaudio2_writing.NO_WAVE]


#
# Waves
#


def wave_audio(wave: Any) -> Audio:
    if not isinstance(wave, AwWave):
        raise UnsupportedError(NO_WAVE_FILES)

    audio = afc.decode_wave(wave.record, aw.wave_data(wave.data, wave.record))
    audio.check()
    return audio


def wave_timing(wave: Any) -> StreamTiming:
    record = _record(wave)
    loop = (record.loop_start, record.loop_end) if record.loops else None
    return StreamTiming(round(record.sample_rate), played_samples(record), loop)


def wave_encoding(wave: Any) -> tuple[int, int]:
    return _record(wave).wave_format, 1


def _record(wave: Any) -> wsys.Wave:
    if isinstance(wave, AwWave):
        return wave.record

    if not isinstance(wave, wsys.Wave):
        raise UnsupportedError(NO_WAVE_FILES)

    return wave


def wave_platform(data: Buffer) -> tuple[Family, Platform]:
    raise UnsupportedError(NO_WAVE_FILES)


def wave_with_loop(data: Buffer, loop: tuple[int, int] | None) -> bytes:
    raise UnsupportedError(NO_WAVE_FILES)


def archive_waves(wave_archive: Any) -> Waves:
    raise UnsupportedError(LOOSE_WAVES)


def wave_archive_files(contents: object) -> list[bytes | memoryview] | None:
    if isinstance(contents, aw.Aw):
        raise UnsupportedError(NO_WAVE_FILES)

    return None


def wave_file(stored: Buffer) -> bytes:
    raise UnsupportedError(NO_WAVE_FILES)


def empty_wave_archive(target: Target) -> bytes:
    return b""


def archived_wave(wave: Buffer) -> bytes:
    raise UnsupportedError(NO_WAVE_FILES)


def write_bank(bank: Bank, target: Target, *, sample_format: int = DSP_ADPCM, closely: bool = False) -> BankFiles:
    return jaudio2_writing.write_bank(bank, sample_format=sample_format, closely=closely)


#
# Sequences
#


# The label of a BMS file's start, and those of the starts of the sound
# effects of the SE collection, by their offset.
MUSIC_LABEL = "start"
EFFECT_LABEL = "SE_{:06X}"


def sequence_of(sequence: Any) -> jaiseq.Sequence:
    if isinstance(sequence, bms.Bms):
        return jaiseq.decode(sequence.data, {MUSIC_LABEL: 0})

    if not isinstance(sequence, bsc.Bsc):
        raise UnsupportedError(NOT_SEQUENCES)

    return jaiseq.decode(sequence.data, effect_labels(sequence))


def effect_labels(collection: bsc.Bsc) -> dict[str, int]:
    starts = (start for group in collection.groups for start in group)
    return {EFFECT_LABEL.format(start): start for start in starts}


def write_sequence(sequence: AnySequence, target: Target) -> bytes:
    if not isinstance(sequence, jaiseq.Sequence) or sequence.dialect.generation != 2:
        raise UnsupportedError("JAudio2 files require a JAudio2 JaiSeq sequence.")

    data, _ = jaiseq.encode(sequence)
    return data


#
# Wave sounds, which JAudio2 doesn't have
#


class _NoWaveSoundEntry:
    pass


WAVE_SOUND_ENTRY = _NoWaveSoundEntry


def wave_sound_entries(contents: object) -> None:
    return None


def empty_wave_sound_data(target: Target) -> tuple[bytes, bytes | None]:
    raise UnsupportedError(NO_WAVE_SOUNDS)


def wave_sound_data_of(data: Any, waves: Waves) -> WaveSoundData:
    raise UnsupportedError(NO_WAVE_SOUNDS)


#
# Streams
#


def stream_layout(data: Buffer) -> StreamLayout:
    stream = strm.read(data)
    tracks = stream_tracks(stream)
    channels = stream.header.channels
    return StreamLayout(Family.JAUDIO2, Platform.WII, channels, tracks)


def stream_of(stream: strm.Strm) -> Stream:
    return Stream(afc.decode_stream(stream), stream_tracks(stream))


def stream_tracks(stream: strm.Strm) -> list[StreamTrack]:
    volume = stream.header.volume
    return [replace(track, volume=volume) for track in stereo_pairs(stream.header.channels)]


def keep_channels(stream: strm.Strm, channels: Sequence[int]) -> strm.Strm:
    return strm.keep_channels(stream, channels)


def stream_timing(stream: strm.Strm) -> StreamTiming:
    header = stream.header
    loop = (header.loop_start, header.loop_end) if header.loops else None
    return StreamTiming(header.sample_rate, header.sample_count, loop)
