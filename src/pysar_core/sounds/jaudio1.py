"""Connect JAudio1 resources to the shared sound API.

The family registry uses this adapter for JAudio1 sequences and AFC streams. AW sample readers are shared with jaudio2
because both generations use that container.
"""

from collections.abc import Sequence
from typing import Any

from pysar_core.binary import Buffer
from pysar_core.codec import afc as afc_codec
from pysar_core.errors import UnsupportedError
from pysar_core.formats.jaudio import afc, bms, ibnk0
from pysar_core.formats.support import Target
from pysar_core.platform import Family, Platform
from pysar_core.sequence import jaiseq
from pysar_core.sequence.jaiseq.jaudio1.dialect import JAUDIO1
from pysar_core.sequence.languages import AnySequence
from pysar_core.sounds import jaudio1_banks, jaudio1_writing, jaudio2_writing, jaudio_programs
from pysar_core.sounds.banks import Bank, BankFiles, Program, ProgramKind
from pysar_core.sounds.jaudio1_banks import NumberedWaves, WaveSystemsData
from pysar_core.sounds.jaudio2 import archive_waves as archive_waves
from pysar_core.sounds.jaudio2 import archived_wave as archived_wave
from pysar_core.sounds.jaudio2 import named_wave_archive as named_wave_archive
from pysar_core.sounds.jaudio2 import wave_audio as wave_audio
from pysar_core.sounds.jaudio2 import wave_encoding as wave_encoding
from pysar_core.sounds.jaudio2 import wave_file as wave_file
from pysar_core.sounds.jaudio2 import wave_platform as wave_platform
from pysar_core.sounds.jaudio2 import wave_references as wave_references
from pysar_core.sounds.jaudio2 import wave_timing as wave_timing
from pysar_core.sounds.jaudio2 import wave_with_loop as wave_with_loop
from pysar_core.sounds.jaudio2 import zone_areas as zone_areas
from pysar_core.sounds.streams import Stream, StreamLayout, StreamSummary, StreamTiming, StreamTrack, stereo_pairs
from pysar_core.sounds.wave_sounds import WaveSoundData
from pysar_core.sounds.waves import DSP_ADPCM, Waves

NO_NEW_WAVE_ARCHIVES = "creating JAudio1 wave archives requires their wave systems and is not supported"
NOT_SEQUENCES = "expected BMS data for a JAudio1 sequence"
NO_WAVE_SOUNDS = "wave sounds are not supported by JAudio1"
START_LABEL = "start"


def waves_of(contents: Any, stored: Any) -> Waves:
    if not isinstance(contents, ibnk0.Ibnk0) or not isinstance(stored, WaveSystemsData):
        raise TypeError(
            f"expected JAudio1 IBNK and wave-system data, got {type(contents).__name__} and {type(stored).__name__}"
        )

    return NumberedWaves(stored)


def bank_instruments(contents: object) -> list[Any] | None:
    if not isinstance(contents, ibnk0.Ibnk0):
        return None

    programs: list[Any] = contents.programs
    return programs


def bank_of(bank: Any, waves: Waves) -> Bank:
    if not isinstance(waves, NumberedWaves):
        raise TypeError(f"expected NumberedWaves for a JAudio1 bank, got {type(waves).__name__}")

    return jaudio1_banks.bank_of(bank, waves)


def stored_region(
    program: Program | None, bank: Any, contents: Any, kind: ProgramKind | None = None, replaced: Any = None
) -> Any:
    if not isinstance(contents, ibnk0.Ibnk0) or not isinstance(bank, NumberedWaves):
        raise TypeError(
            f"expected a JAudio1 IBNK and its numbered waves, got {type(contents).__name__} and {type(bank).__name__}"
        )

    played = jaudio1_banks.bank_of(contents, bank)
    gap = (jaudio1_banks.OWN_WAVE_SYSTEM, jaudio2_writing.NO_WAVE)
    storing = jaudio_programs.Storing(contents, played, bank, bank.address, gap)
    return jaudio_programs.stored_program(storing, program, kind, replaced)


def program_kind(contents: Any, number: int) -> ProgramKind | None:
    if not isinstance(contents, ibnk0.Ibnk0):
        return None

    return jaudio1_banks.program_kind(contents, number)


def wave_archive_files(contents: object) -> list[bytes | memoryview] | None:
    return None


def empty_wave_archive(target: Target) -> bytes:
    raise UnsupportedError(NO_NEW_WAVE_ARCHIVES)


def write_bank(bank: Bank, target: Target, *, sample_format: int = DSP_ADPCM, closely: bool = False) -> BankFiles:
    return jaudio1_writing.write_bank(bank, target, sample_format=sample_format, closely=closely)


def sequence_of(sequence: Any) -> jaiseq.Sequence:
    if not isinstance(sequence, bms.Bms):
        raise UnsupportedError(NOT_SEQUENCES)

    return jaiseq.decode(sequence.data, {START_LABEL: 0}, JAUDIO1)


def write_sequence(sequence: AnySequence, target: Target) -> bytes:
    if not isinstance(sequence, jaiseq.Sequence) or sequence.dialect.generation != 1:
        raise UnsupportedError(
            f"sequences for JAudio1 require the JAudio1 sequence dialect, got {sequence.dialect.name!r}"
        )

    data, _ = jaiseq.encode(sequence)
    return data


class _NoWaveSoundEntry:
    pass


WAVE_SOUND_ENTRY = _NoWaveSoundEntry


def wave_sound_entries(contents: object) -> None:
    return None


def empty_wave_sound_data(target: Target) -> tuple[bytes, bytes | None]:
    raise UnsupportedError(NO_WAVE_SOUNDS)


def wave_sound_data_of(data: Any, waves: Waves) -> WaveSoundData:
    raise UnsupportedError(NO_WAVE_SOUNDS)


def stream_layout(data: Buffer) -> StreamLayout:
    stream = afc.read(data)
    return StreamLayout(Family.JAUDIO1, Platform.GAMECUBE, afc.CHANNELS, stream_tracks(stream))


def stream_of(stream: afc.AfcStream) -> Stream:
    return Stream(afc_codec.decode_afc_stream(stream), stream_tracks(stream))


def stream_tracks(stream: afc.AfcStream) -> list[StreamTrack]:
    return stereo_pairs(afc.CHANNELS)


def keep_channels(stream: afc.AfcStream, channels: Sequence[int]) -> afc.AfcStream:
    if tuple(channels) != tuple(range(afc.CHANNELS)):
        raise UnsupportedError(f"channel order for AFC must be (0, 1). Got {tuple(channels)!r}")

    return stream


def stream_timing(stream: afc.AfcStream) -> StreamTiming:
    header = stream.header
    loop = (header.loop_start, header.sample_count) if header.loops else None
    return StreamTiming(header.sample_rate, header.sample_count, loop)


def stream_summary(data: Buffer) -> StreamSummary:
    # afc.read() reads the header and the padding after the frames, and only takes a view of the frames
    stream = afc.read(data)
    return StreamSummary(stream_timing(stream), len(stream_tracks(stream)))
