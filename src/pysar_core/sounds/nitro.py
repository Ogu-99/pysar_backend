"""Adapt DS sound files to playable banks and streams.

The family registry uses this module for DS audio and sequence conversion. BankWaves combines archive samples with
synthesized PSG waves under one set of wave indices.
"""

from collections.abc import Callable, Sequence
from dataclasses import replace
from functools import partial

from pysar_core.binary import Buffer
from pysar_core.codec import nitro as codec
from pysar_core.codec.audio import Audio, SampleArray
from pysar_core.errors import UnsupportedError, WriteError
from pysar_core.formats import FileKind
from pysar_core.formats.nitro import sbnk, ssar, sseq, strm, swar, swav
from pysar_core.formats.nitro.sbnk import (
    INST_DIRECT_PCM,
    INST_NOISE,
    INST_NULL,
    INST_PCM,
    INST_PSG,
    RELEASE_AFTER_IGNORING,
    RELEASE_IGNORING_LENGTH,
    SNDDrumSet,
    SNDInstData,
    SNDInstParam,
    SNDKeySplit,
)
from pysar_core.formats.support import Target
from pysar_core.platform import Family, Platform
from pysar_core.sequence import bytecode
from pysar_core.sequence.commands import FULL_VOLUME
from pysar_core.sequence.languages import AnySequence, seq_language
from pysar_core.sounds import nitro_banks
from pysar_core.sounds.banks import (
    ALL_VALUES,
    INTERPOLATION_NONE,
    Area,
    Bank,
    BankFiles,
    Instrument,
    KeyRegion,
    Program,
    ProgramKind,
    VelocityRegion,
)
from pysar_core.sounds.nitro_banks import WaveData
from pysar_core.sounds.streams import Stream, StreamLayout, StreamSummary, StreamTiming, StreamTrack
from pysar_core.sounds.wave_sounds import WaveSoundData
from pysar_core.sounds.waves import DSP_ADPCM, DecodedCache, FileWaves, Waves, WaveSummary, check_loop

PSG_RATE = codec.PSG_RATE
PSG_DUTIES = codec.PSG_DUTIES
SEQUENCE_LABEL = "SEQ"
ARCHIVE_LABEL = "SEQ_{}"

WaveArchiveSlots = Callable[[int], Buffer | swar.Swar | None]

SINGLE_KINDS = {
    INST_PCM: ProgramKind.SINGLE,
    INST_PSG: ProgramKind.PSG,
    INST_NOISE: ProgramKind.NOISE,
    INST_DIRECT_PCM: ProgramKind.DIRECT_PCM,
    INST_NULL: ProgramKind.NULL,
}


class _Wave:
    def __init__(self, decode: Callable[[], Audio], summary: WaveSummary) -> None:
        self.decode = decode
        self.summary = summary


class BankWaves:
    def __init__(
        self, stored: WaveArchiveSlots, played: Sequence[tuple[int, int]], unplayed: Sequence[tuple[int, int]] = ()
    ) -> None:
        self._stored = stored
        self._archives: dict[int, swar.Swar] = {}
        self._indexes: dict[tuple[int, int], int] = {}
        self._locations: list[tuple[int, int] | None] = []
        self._waves: list[_Wave] = []
        for slot, number in played:
            self._add_archive_wave(slot, number)

        self._first_square = len(self._waves)
        for duty in range(PSG_DUTIES):
            square = partial(codec.psg_square, duty)
            self._add(_synthesized(square, PSG_DUTIES), None)

        self._noise = len(self._waves)
        self._add(_synthesized(codec.psg_noise, codec.NOISE_PERIOD), None)
        for slot, number in unplayed:
            self._add_archive_wave(slot, number)

        self._decoded = DecodedCache()

    def __len__(self) -> int:
        return len(self._waves)

    def index_of(self, data: SNDInstData) -> int | None:
        param = data.param
        if data.type in (sbnk.INST_PCM, sbnk.INST_DIRECT_PCM):
            return self._indexes.get((param.wave_arc_index, param.wave_index))

        if data.type == sbnk.INST_PSG:
            duty = param.wave_index
            return self._first_square + duty if 0 <= duty < PSG_DUTIES else None

        if data.type == sbnk.INST_NOISE:
            return self._noise

        return None

    def number_of(self, slot: int, index: int) -> int | None:
        return self._indexes.get((slot, index))

    def location(self, index: int) -> tuple[int, int] | None:
        return self._locations[index]

    def wave_data(self, index: int) -> WaveData | None:
        if not 0 <= index < len(self._waves):
            return None

        location = self._locations[index]
        if location is not None:
            slot, number = location
            return sbnk.INST_PCM, (number, slot)

        return self.psg_data(index)

    def psg_data(self, index: int) -> WaveData | None:
        squares = range(self._first_square, self._first_square + PSG_DUTIES)
        if index in squares:
            return sbnk.INST_PSG, (index - self._first_square, 0)

        return (sbnk.INST_NOISE, (0, 0)) if index == self._noise else None

    def summary(self, index: int) -> WaveSummary:
        return self._waves[index].summary

    def audio(self, index: int) -> Audio:
        audio = self._decoded.get(index)
        if audio is None:
            audio = self._waves[index].decode()
            self._decoded[index] = audio

        return audio

    def _add(self, wave: _Wave, location: tuple[int, int] | None) -> None:
        self._waves.append(wave)
        self._locations.append(location)

    def _add_archive_wave(self, slot: int, number: int) -> None:
        if (slot, number) in self._indexes:
            return

        archive = self._archive(slot)
        if archive is None or not 0 <= number < len(archive.waves):
            return

        wave = swav.read_wave_data(archive.waves[number])
        self._indexes[slot, number] = len(self._waves)
        decoded = _Wave(lambda: _wave_audio(wave), _wave_summary(wave))
        self._add(decoded, (slot, number))

    def _archive(self, slot: int) -> swar.Swar | None:
        if slot not in self._archives:
            stored = self._stored(slot)
            if stored is None:
                return None

            parsed = stored if isinstance(stored, swar.Swar) else swar.read(stored)
            self._archives[slot] = parsed

        return self._archives[slot]


def _synthesized(make: Callable[[], SampleArray], length: int) -> _Wave:
    def decode() -> Audio:
        return Audio([make()], PSG_RATE, (0, length))

    return _Wave(decode, WaveSummary(PSG_RATE, length, 1, loop_start=0))


def _wave_audio(wave: swav.SNDWaveData) -> Audio:
    param = wave.param
    return codec.decode_wave(
        param.format,
        wave.samples,
        loop_flag=param.loopflag,
        loop_start=param.loopstart,
        loop_length=param.looplen,
        sample_rate=param.rate,
    )


def _wave_summary(wave: swav.SNDWaveData) -> WaveSummary:
    param = wave.param
    count = swav.sample_count(param)
    loop = codec.wave_loop(param.format, param.loopflag, param.loopstart, param.looplen)
    loop_start = None if loop is None else loop[0]
    return WaveSummary(param.rate, count, 1, loop_start=loop_start)


def _played_waves(bank: sbnk.Sbnk) -> list[tuple[int, int]]:
    played = []
    for instrument in bank.instruments:
        for region in [] if instrument is None else sbnk.key_regions(instrument):
            data = region.instrument
            if data.type in (sbnk.INST_PCM, sbnk.INST_DIRECT_PCM):
                played.append((data.param.wave_arc_index, data.param.wave_index))

    return played


def waves_of(contents: object, stored: WaveArchiveSlots) -> Waves:
    if not isinstance(contents, sbnk.Sbnk):
        raise UnsupportedError("archives for DS do not support wave sounds")

    return BankWaves(stored, _played_waves(contents), contents.unplayed_waves)


def wave_references(contents: object) -> Sequence[SNDInstParam]:
    if not isinstance(contents, sbnk.Sbnk):
        return []

    return [
        region.instrument.param
        for instrument in contents.instruments
        if instrument is not None
        for region in sbnk.key_regions(instrument)
        if region.instrument.type in (sbnk.INST_PCM, sbnk.INST_DIRECT_PCM)
    ]


def named_wave_archive(reference: object) -> int | None:
    return None


def wave_audio(wave: swav.Swav) -> Audio:
    return _wave_audio(wave.wave)


def wave_timing(wave: swav.Swav) -> StreamTiming:
    param = wave.wave.param
    count = swav.sample_count(param)
    loop = (swav.loop_start_sample(param), count) if param.loopflag else None
    return StreamTiming(param.rate, count, loop)


def wave_encoding(wave: swav.Swav) -> tuple[int, int]:
    return wave.wave.param.format, 1


def wave_platform(data: Buffer) -> tuple[Family, Platform]:
    swav.read(data)
    return Family.NITRO, Platform.DS


def wave_with_loop(data: Buffer, loop: tuple[int, int] | None) -> bytes:
    wave = swav.read(data)
    param = wave.wave.param
    stored = swav.sample_count(param)
    start, end = loop if loop is not None else (0, stored)
    check_loop(start, end, stored)

    per_word = codec.SAMPLES_PER_WORD[param.format]
    header_words = codec.IMA_ADPCM_HEADER_WORDS if param.format == codec.IMA_ADPCM else 0
    end_word = header_words + end // per_word
    aligned = not start % per_word and not end % per_word
    if aligned and end_word >= codec.MIN_WAVE_WORDS:
        loop_word = header_words + start // per_word
        looped = replace(param, loopflag=loop is not None, loopstart=loop_word, looplen=end_word - loop_word)
        kept = bytes(wave.wave.samples[: end_word * codec.WORD_SIZE])
        wave.wave = swav.SNDWaveData(looped, kept)
        return swav.write(wave)

    samples = codec.decode_samples(param.format, wave.wave.samples, end)
    audio = Audio([samples], param.rate, loop)
    wave.wave = codec.encode_wave(audio, encoding=param.format)
    return swav.write(wave)


def wave_file(stored: Buffer) -> bytes:
    return swav.write(swav.Swav(swav.read_wave_data(stored)))


def empty_wave_archive(target: Target) -> bytes:
    return swar.write(swar.Swar([], target.version(FileKind.WAVE_ARCHIVE)))


def archived_wave(wave: Buffer) -> bytes:
    return swav.write_wave_data(swav.read(wave).wave)


def archive_waves(wave_archive: swar.Swar) -> Waves:
    return FileWaves(wave_archive.waves, swav.read_wave_data, _wave_audio, _wave_summary)


def wave_archive_files(contents: object) -> list[bytes | memoryview] | None:
    return contents.waves if isinstance(contents, swar.Swar) else None


def bank_instruments(contents: object) -> list[sbnk.Instrument | None] | None:
    return contents.instruments if isinstance(contents, sbnk.Sbnk) else None


def bank_of(bank: sbnk.Sbnk, waves: Waves) -> Bank:
    if not isinstance(waves, BankWaves):
        raise TypeError(f"expected BankWaves from waves_of(), got {type(waves).__name__}")

    programs: list[Program | None] = []
    for instrument in bank.instruments:
        regions = [] if instrument is None else sbnk.key_regions(instrument)
        key_regions = []
        for region in regions:
            played = _instrument_of(region.instrument, waves)
            if played is not None:
                velocities = (VelocityRegion(ALL_VALUES, played),)
                key_range = range(region.low, region.high + 1)
                key_regions.append(KeyRegion(key_range, velocities))

        programs.append(tuple(key_regions) or None)

    kinds = [_kind_of(instrument) for instrument in bank.instruments]
    return Bank(programs, waves, kinds)


def program_kind(contents: sbnk.Sbnk, number: int) -> ProgramKind | None:
    instruments = contents.instruments
    return _kind_of(instruments[number]) if 0 <= number < len(instruments) else None


def _kind_of(instrument: sbnk.Instrument | None) -> ProgramKind | None:
    if instrument is None:
        return None

    if isinstance(instrument, SNDDrumSet):
        return ProgramKind.DRUM_SET

    if isinstance(instrument, SNDKeySplit):
        return ProgramKind.KEY_SPLIT

    return SINGLE_KINDS.get(instrument.type)


def _instrument_of(data: SNDInstData, waves: BankWaves) -> Instrument | None:
    wave = waves.index_of(data)
    if wave is None:
        return None

    param = data.param
    ignores_length = param.release == RELEASE_IGNORING_LENGTH
    release = RELEASE_AFTER_IGNORING if ignores_length else param.release
    return Instrument(
        wave=wave,
        attack=param.attack,
        decay=param.decay,
        sustain=param.sustain,
        release=release,
        original_key=param.original_key,
        volume=FULL_VOLUME,
        pan=param.pan,
        ignores_note_off=ignores_length,
        interpolation=INTERPOLATION_NONE,
    )


def stored_region(
    program: Program | None,
    bank: BankWaves,
    contents: sbnk.Sbnk,
    kind: ProgramKind | None = None,
    replaced: sbnk.Instrument | None = None,
) -> sbnk.Instrument | None:
    if not isinstance(bank, BankWaves):
        raise TypeError(f"expected BankWaves from waves_of(), got {type(bank).__name__}")

    return nitro_banks.stored_instrument(program, bank.wave_data, kind)


def zone_areas(contents: sbnk.Sbnk, number: int) -> list[Area]:
    instruments = contents.instruments
    instrument = instruments[number] if 0 <= number < len(instruments) else None
    regions = [] if instrument is None else sbnk.key_regions(instrument)
    return [(range(region.low, region.high + 1), ALL_VALUES) for region in regions]


def write_bank(bank: Bank, target: Target, *, sample_format: int = DSP_ADPCM, closely: bool = False) -> BankFiles:
    waves = bank.waves
    psg_of = waves.psg_data if isinstance(waves, BankWaves) else _no_psg
    made = nitro_banks.new_bank(bank, psg_of, sample_format=sample_format, closely=closely)
    made.bank.version = target.version(FileKind.BANK)
    made.waves.version = target.version(FileKind.WAVE_ARCHIVE)
    return BankFiles(sbnk.write(made.bank), swar.write(made.waves), made.warnings)


def _no_psg(index: int) -> WaveData | None:
    return None


def sequence_labels(sequence: sseq.Sseq | ssar.Ssar) -> dict[str, int]:
    if isinstance(sequence, sseq.Sseq):
        return {SEQUENCE_LABEL: 0}

    return {
        ARCHIVE_LABEL.format(number): info.offset for number, info in enumerate(sequence.sequences) if info is not None
    }


def sequence_of(sequence: sseq.Sseq | ssar.Ssar) -> bytecode.Sequence:
    labels = sequence_labels(sequence)
    return seq_language(Family.NITRO).decode(sequence.sequence_data, labels)


def write_sequence(sequence: AnySequence, target: Target) -> bytes:
    language = seq_language(Family.NITRO)
    if not isinstance(sequence, bytecode.Sequence) or not language.takes(sequence):
        raise WriteError(f"cannot store sequence dialect {sequence.dialect.name!r} in a DS sequence")

    code, _ = language.encode(sequence)
    version = target.version(FileKind.SEQUENCE)
    return sseq.write(sseq.Sseq(code, version))


class _NoWaveSoundEntry:
    pass


WAVE_SOUND_ENTRY = _NoWaveSoundEntry


def wave_sound_entries(contents: object) -> None:
    return None


def empty_wave_sound_data(target: Target) -> tuple[bytes, bytes | None]:
    raise UnsupportedError("archives for DS do not support wave sounds")


def wave_sound_data_of(data: object, waves: Waves) -> WaveSoundData:
    raise UnsupportedError("archives for DS do not support wave sounds")


def _stream_track(stream: strm.Strm) -> StreamTrack:
    return StreamTrack(tuple(range(stream.info.num_channels)))


def stream_layout(data: Buffer) -> StreamLayout:
    stream = strm.read(data)
    channels = stream.info.num_channels
    return StreamLayout(Family.NITRO, Platform.DS, channels, [_stream_track(stream)])


def stream_of(stream: strm.Strm) -> Stream:
    info = stream.info
    layout = codec.StreamLayout(
        info.num_channels,
        info.num_blocks,
        info.block_size,
        info.block_samples,
        info.last_block_size,
        info.last_block_samples,
    )
    timing = stream_timing(stream)
    loop_start = timing.loop[0] if timing.loop is not None else None
    audio = codec.decode_stream(
        info.format, stream.sample_data, layout, sample_rate=info.sample_rate, loop_start=loop_start
    )
    return Stream(audio, [_stream_track(stream)])


def stream_tracks(stream: strm.Strm) -> list[StreamTrack]:
    return [_stream_track(stream)]


def keep_channels(stream: strm.Strm, channels: Sequence[int]) -> strm.Strm:
    return strm.keep_channels(stream, channels)


def stream_timing(stream: strm.Strm) -> StreamTiming:
    info = stream.info
    loop = (info.loop_start, info.loop_end) if info.loop_flag else None
    return StreamTiming(info.sample_rate, info.loop_end, loop)


def stream_summary(data: Buffer) -> StreamSummary:
    # strm.read() reads the headers and only takes a view of the samples
    stream = strm.read(data)
    return StreamSummary(stream_timing(stream), len(stream_tracks(stream)))
