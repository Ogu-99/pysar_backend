"""Select sound adapters for each archive family.

sound_formats() returns the adapter used by model and conversion code. Shared bank and wave types describe playable
content independently of its file format.
"""

from collections.abc import Mapping, Sequence
from typing import Any, Protocol

from pysar_core.binary import Buffer
from pysar_core.codec.audio import Audio
from pysar_core.errors import UnsupportedError
from pysar_core.formats.support import Target, platform_named, platform_support
from pysar_core.platform import Family, Platform
from pysar_core.sequence.languages import AnySequence
from pysar_core.sounds import alto, jaudio1, jaudio2, nitro, nw, nw4r
from pysar_core.sounds.banks import (
    ALL_VALUES,
    Area,
    Bank,
    BankFiles,
    Instrument,
    KeyRegion,
    Program,
    ProgramKind,
    VelocityRegion,
    Zone,
)
from pysar_core.sounds.streams import Stream, StreamLayout, StreamSummary, StreamTiming, StreamTrack
from pysar_core.sounds.wave_sounds import WaveSoundData, WaveSoundEntry
from pysar_core.sounds.waves import DSP_ADPCM, DecodedWaves, WaveReference, Waves, WaveSummary


class SoundFormats(Protocol):
    def waves_of(self, contents: Any, stored: Any) -> Waves: ...

    def wave_references(self, contents: object) -> Sequence[WaveReference]: ...

    def named_wave_archive(self, reference: WaveReference) -> int | None: ...

    def bank_instruments(self, contents: object) -> list[Any] | None: ...

    def bank_of(self, bank: Any, waves: Waves) -> Bank: ...

    def stored_region(
        self, program: Program | None, bank: Any, contents: Any, kind: ProgramKind | None = None, replaced: Any = None
    ) -> Any: ...

    def program_kind(self, contents: Any, number: int) -> ProgramKind | None: ...

    def zone_areas(self, contents: Any, number: int) -> list[Area]: ...

    def wave_audio(self, wave: Any) -> Audio: ...

    def wave_timing(self, wave: Any) -> StreamTiming: ...

    def wave_encoding(self, wave: Any) -> tuple[int, int]: ...

    def wave_platform(self, data: Buffer) -> tuple[Family, Platform]: ...

    def wave_with_loop(self, data: Buffer, loop: tuple[int, int] | None) -> bytes: ...

    def archive_waves(self, wave_archive: Any) -> Waves: ...

    def wave_archive_files(self, contents: object) -> list[bytes | memoryview] | None: ...

    def wave_file(self, stored: Buffer) -> bytes: ...

    def empty_wave_archive(self, target: Target) -> bytes: ...

    def archived_wave(self, wave: Buffer) -> bytes: ...

    def sequence_of(self, sequence: Any) -> AnySequence: ...

    def write_sequence(self, sequence: AnySequence, target: Target) -> bytes: ...

    @property
    def WAVE_SOUND_ENTRY(self) -> type:
        """Return the concrete record type used for wave-sound entries."""
        ...

    def wave_sound_entries(self, contents: object) -> list[Any] | None: ...

    def empty_wave_sound_data(self, target: Target) -> tuple[bytes, bytes | None]: ...

    def wave_sound_data_of(self, data: Any, waves: Waves) -> WaveSoundData: ...

    def stream_layout(self, data: Buffer) -> StreamLayout: ...

    def stream_of(self, stream: Any) -> Stream: ...

    def stream_tracks(self, stream: Any) -> list[StreamTrack]: ...

    def keep_channels(self, stream: Any, channels: Sequence[int]) -> Any: ...

    def stream_timing(self, stream: Any) -> StreamTiming: ...

    def stream_summary(self, data: Buffer) -> StreamSummary:
        """Read a stream file's stream_timing() and track count without reading its samples."""
        ...

    def write_bank(
        self, bank: Bank, target: Target, *, sample_format: int = DSP_ADPCM, closely: bool = False
    ) -> BankFiles: ...


SOUND_FORMATS: Mapping[Family, SoundFormats] = {
    Family.ALTO: alto,
    Family.NITRO: nitro,
    Family.NW4R: nw4r,
    Family.CTR: nw,
    Family.CAFE: nw,
    Family.JAUDIO1: jaudio1,
    Family.JAUDIO2: jaudio2,
}


def sound_formats(family: Family, platform: Platform) -> SoundFormats:
    module = SOUND_FORMATS.get(family)
    if module is None or not platform_support(family, platform).versions:
        raise UnsupportedError(f"unsupported sound platform {platform_named(family, platform)!r}")

    return module


__all__ = [
    "ALL_VALUES",
    "Bank",
    "BankFiles",
    "DecodedWaves",
    "Instrument",
    "KeyRegion",
    "Program",
    "ProgramKind",
    "SoundFormats",
    "Stream",
    "StreamLayout",
    "StreamSummary",
    "StreamTiming",
    "StreamTrack",
    "VelocityRegion",
    "WaveReference",
    "WaveSoundData",
    "WaveSoundEntry",
    "WaveSummary",
    "Waves",
    "Zone",
    "sound_formats",
]
