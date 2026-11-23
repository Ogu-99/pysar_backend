"""Adapt 3DS and Wii U sound files to the shared sound API.

The family registry uses this module for newer NintendoWare banks and streams. WaveIdWaves resolves archive references
lazily and preserves the bank's wave-table numbering. A standalone ADTS file (aac.AdtsFile) plays as a stream without a
loop, after NintendoWare's encoder delay. A standalone Nintendo Opus file (nxopus.OpusFile) plays as a stream with the
loop its context chunk gives.
"""

from collections.abc import Callable, Sequence
from dataclasses import replace

from pysar_core.binary import Buffer
from pysar_core.codec import aac, dsp_adpcm
from pysar_core.codec.audio import Audio
from pysar_core.codec.nw import decode_stream, decode_wave, encode_wave, wave_loop
from pysar_core.errors import RenderError, UnsupportedError, WriteError
from pysar_core.formats import FileKind, nxopus
from pysar_core.formats.nw import bnk, seq, stm, war, wav, wsd
from pysar_core.formats.nw.bnk import table_parts
from pysar_core.formats.nw.common import (
    INVALID_ID,
    DspAdpcmInfo,
    DspAdpcmLoopParam,
    ItemType,
    family_of,
    make_item_id,
    needed_options,
    split_item_id,
)
from pysar_core.formats.nw.notes import AdshrCurve, WaveId, WaveIdIndex
from pysar_core.formats.support import Target
from pysar_core.platform import Family, Platform
from pysar_core.sequence import bytecode
from pysar_core.sequence.languages import AnySequence, seq_language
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
    zones_of,
)
from pysar_core.sounds.programs import check_bank_programs, stored_at
from pysar_core.sounds.streams import Stream, StreamLayout, StreamSummary, StreamTiming, StreamTrack, stereo_pairs
from pysar_core.sounds.wave_sounds import WaveSoundData, WaveSoundEntry
from pysar_core.sounds.waves import DSP_ADPCM, FileWaves, WaveReference, Waves, WaveSummary, check_loop

WaveArchiveData = Callable[[int], Buffer | war.WaveArchive]
FIRST_WAVE_ARCHIVE = 0
WAVE_SOUND_ENTRY = wsd.WaveSound


class CwavWaves(FileWaves[wav.Wave]):
    def __init__(self, files: Sequence[Buffer]) -> None:
        super().__init__(files, wav.read, decode_wave, _summary)


def _summary(wave: wav.Wave) -> WaveSummary:
    info = wave.info
    channels = len(info.channels)
    loop = wave_loop(info)
    loop_start = None if loop is None else loop[0]
    return WaveSummary(info.sample_rate, info.loop_end, channels, loop_start=loop_start)


class WaveIdWaves:
    def __init__(self, wave_ids: list[WaveId], wave_archives: WaveArchiveData) -> None:
        self._wave_ids = wave_ids
        self._wave_archives = wave_archives
        self._read: dict[int, CwavWaves] = {}

    def __len__(self) -> int:
        return len(self._wave_ids)

    def summary(self, index: int) -> WaveSummary:
        waves, wave = self._find(index)
        return waves.summary(wave)

    def audio(self, index: int) -> Audio:
        waves, wave = self._find(index)
        return waves.audio(wave)

    def location(self, index: int) -> tuple[int, int]:
        wave_id = self._wave_ids[index]
        archive_index = wave_archive_index(wave_id)
        if archive_index is None:
            raise RenderError(f"wave {index!r} does not name a wave archive")

        return archive_index, wave_id.wave_index

    def _find(self, index: int) -> tuple[CwavWaves, int]:
        archive_index, wave_index = self.location(index)
        waves = self._read.get(archive_index)
        if waves is None:
            stored = self._wave_archives(archive_index)
            if not isinstance(stored, war.WaveArchive):
                stored = war.read(stored)

            # Keep a snapshot of the wave list so later archive edits cannot change this collection.
            waves = CwavWaves(list(stored.waves))
            self._read[archive_index] = waves

        if not 0 <= wave_index < len(waves):
            raise RenderError(f"wave archive {archive_index!r} has no wave at index {wave_index!r}")

        return waves, wave_index


def wave_archive_index(wave_id: WaveId) -> int | None:
    found = split_item_id(wave_id.wave_archive_id)
    if found is None or found[0] is not ItemType.WAVE_ARCHIVE:
        return None

    return found[1]


def _plays(wave_id: WaveId) -> bool:
    has_archive = wave_archive_index(wave_id) is not None
    return has_archive and wave_id.wave_index != INVALID_ID


def waves_of(contents: bnk.Bank | wsd.WaveSoundSet, wave_archives: WaveArchiveData) -> Waves:
    if isinstance(contents, bnk.Bank):
        return WaveIdWaves(bnk.wave_ids_of(contents).table, wave_archives)

    return WaveIdWaves(wsd.wave_ids_of(contents).table, wave_archives)


def wave_archives_named(contents: object) -> set[int]:
    if isinstance(contents, bnk.Bank):
        wave_ids = bnk.wave_ids_of(contents).table
    elif isinstance(contents, wsd.WaveSoundSet):
        wave_ids = wsd.wave_ids_of(contents).table
    else:
        return set()

    indices = (wave_archive_index(wave_id) for wave_id in wave_ids)
    return {index for index in indices if index is not None}


def wave_ids_in(contents: object) -> list[WaveId]:
    if isinstance(contents, bnk.Bank):
        return [region.wave_id for region in bnk.velocity_regions(contents)]

    if isinstance(contents, wsd.WaveSoundSet):
        return [note.wave_id for wave_sound in contents.wave_sounds for note in wave_sound.notes]

    return []


def wave_references(contents: object) -> list[WaveId]:
    return wave_ids_in(contents)


def named_wave_archive(reference: WaveReference) -> int | None:
    return wave_archive_index(reference) if isinstance(reference, WaveId) else None


def wave_audio(wave: wav.Wave) -> Audio:
    return decode_wave(wave)


def wave_timing(wave: wav.Wave) -> StreamTiming:
    info = wave.info
    return StreamTiming(info.sample_rate, info.loop_end, wave_loop(info))


def wave_encoding(wave: wav.Wave) -> tuple[int, int]:
    return wave.info.encoding, len(wave.info.channels)


def wave_platform(data: Buffer) -> tuple[Family, Platform]:
    platform = wav.read(data).platform
    return family_of(platform), platform


def wave_with_loop(data: Buffer, loop: tuple[int, int] | None) -> bytes:
    wave = wav.read(data)
    info = wave.info
    stored = min(wav.samples_in(info.encoding, len(each)) for each in wave.samples)
    start, end = loop if loop is not None else (0, info.loop_end)
    check_loop(start, end, stored)
    if info.encoding == wav.ENCODING_IMA_ADPCM and loop is not None and (not info.looped or start != info.loop_start):
        raise UnsupportedError(f"cannot create or move IMA-ADPCM loop to sample {start!r}")

    info.looped = loop is not None
    info.loop_start = start
    info.loop_end = end
    if wav.ORIGINAL_LOOP_START.available_in(wave.version):
        info.original_loop_start = start

    for channel, samples in zip(info.channels, wave.samples, strict=True):
        if not isinstance(channel.adpcm, DspAdpcmInfo):
            continue

        param = channel.adpcm.param
        state = dsp_adpcm.state_at(samples, param.coef, start, hist1=param.yn1, hist2=param.yn2)
        channel.adpcm.loop_param = DspAdpcmLoopParam(
            loop_pred_scale=state.predictor_scale, loop_yn1=state.hist1, loop_yn2=state.hist2
        )

    # Retain stored samples beyond the loop. Pad only the part that extends past the stored data.
    stored = wav.stored_sample_count(info, wave.platform)
    size = wav.stored_size(info.encoding, stored)
    wave.samples = [bytes(samples[:size]).ljust(size, b"\0") for samples in wave.samples]
    return wav.write(wave)


def archive_waves(wave_archive: war.WaveArchive) -> Waves:
    return CwavWaves(wave_archive.waves)


def wave_archive_files(contents: object) -> list[bytes | memoryview] | None:
    return contents.waves if isinstance(contents, war.WaveArchive) else None


def wave_file(stored: Buffer) -> bytes:
    return bytes(stored)


def empty_wave_archive(target: Target) -> bytes:
    version = target.version(FileKind.WAVE_ARCHIVE)
    return war.write(war.WaveArchive([], target.platform, version))


def archived_wave(wave: Buffer) -> bytes:
    return bytes(wave)


def bank_instruments(contents: object) -> list[bnk.Instrument | None] | None:
    return contents.instruments if isinstance(contents, bnk.Bank) else None


def bank_of(bank: bnk.Bank, waves: Waves) -> Bank:
    wave_ids = bnk.wave_ids_of(bank)
    programs = [_program_of(instrument, wave_ids) for instrument in bank.instruments]
    kinds = [_kind_of(instrument) for instrument in bank.instruments]
    return Bank(programs, waves, kinds)


def program_kind(contents: bnk.Bank, number: int) -> ProgramKind | None:
    instruments = contents.instruments
    instrument = instruments[number] if 0 <= number < len(instruments) else None
    return _kind_of(instrument)


def _kind_of(instrument: bnk.Instrument | None) -> ProgramKind | None:
    if instrument is None:
        return None

    keys = table_parts(instrument.key_regions)
    if len(keys) != 1 or keys[0][0] != ALL_VALUES:
        return ProgramKind.KEY_REGIONS

    velocities = table_parts(keys[0][1].velocity_regions)
    if len(velocities) == 1 and velocities[0][0] == ALL_VALUES:
        return ProgramKind.SINGLE

    return ProgramKind.VELOCITY_SPLIT


def _program_of(instrument: bnk.Instrument | None, wave_ids: WaveIdIndex) -> Program | None:
    if instrument is None:
        return None

    key_regions = []
    for keys, key_region in table_parts(instrument.key_regions):
        velocity_regions = [
            VelocityRegion(velocities, _instrument(region, wave_ids))
            for velocities, region in table_parts(key_region.velocity_regions)
            if _plays(region.wave_id)
        ]
        if velocity_regions:
            key_regions.append(KeyRegion(keys, tuple(velocity_regions)))

    return tuple(key_regions) or None


def _instrument(region: bnk.VelocityRegion, wave_ids: WaveIdIndex) -> Instrument:
    curve = region.adshr_curve
    return Instrument(
        wave=wave_ids.add(region.wave_id),
        attack=curve.attack,
        hold=curve.hold,
        decay=curve.decay,
        sustain=curve.sustain,
        release=curve.release,
        original_key=region.original_key,
        tune=region.pitch,
        volume=region.volume,
        pan=region.pan,
        surround_pan=region.surround_pan,
        ignores_note_off=region.ignore_note_off,
        alternate_assign=region.key_group,
        interpolation=region.interpolation_type,
    )


def stored_region(
    program: Program | None,
    bank: bnk.Bank,
    contents: bnk.Bank,
    kind: ProgramKind | None = None,
    replaced: bnk.Instrument | None = None,
) -> bnk.Instrument | None:
    """Return the bank record of a program.

    Each region keeps the options of the replaced region at its lowest key and velocity, plus those its settings need.
    """
    try:
        return bank_instrument(program, bnk.wave_ids_of(bank).table, replaced)
    except ValueError as error:
        raise WriteError("cannot store program regions in NintendoWare bank") from error


def zone_areas(contents: bnk.Bank, number: int) -> list[Area]:
    instruments = contents.instruments
    region = instruments[number] if 0 <= number < len(instruments) else None
    program = _program_of(region, bnk.wave_ids_of(contents))
    return [(zone.keys, zone.velocities) for zone in zones_of(program)]


def write_bank(bank: Bank, target: Target, *, sample_format: int = DSP_ADPCM, closely: bool = False) -> BankFiles:
    check_bank_programs(bank)
    platform = target.platform
    archive_id = make_item_id(ItemType.WAVE_ARCHIVE, FIRST_WAVE_ARCHIVE)
    wave_ids = [WaveId(archive_id, index) for index in range(len(bank.waves))]
    try:
        instruments = [bank_instrument(program, wave_ids) for program in bank.programs]
    except ValueError as error:
        raise WriteError("cannot store instrument regions in NintendoWare bank") from error

    contents = bnk.Bank(instruments, platform, target.version(FileKind.BANK))
    wave_version = target.version(FileKind.WAVE)
    waves = [
        encode_wave(
            bank.waves.audio(index), encoding=sample_format, platform=platform, version=wave_version, closely=closely
        )
        for index in range(len(bank.waves))
    ]
    wave_archive = war.WaveArchive([wav.write(wave) for wave in waves], platform, target.version(FileKind.WAVE_ARCHIVE))
    return BankFiles(bnk.write(contents), war.write(wave_archive))


def bank_instrument(
    program: Program | None, wave_ids: list[WaveId], replaced: bnk.Instrument | None = None
) -> bnk.Instrument | None:
    if not program:
        return None

    stored = _stored_regions(replaced)
    key_parts = []
    for key_region in program:
        velocity_parts = []
        for region in key_region.velocities:
            found = stored_at(stored, key_region.keys, region.velocities)
            velocity_parts.append((region.velocities, _velocity_region(region.instrument, wave_ids, found)))

        velocities = bnk.region_table(velocity_parts)
        if velocities is not None:
            key_parts.append((key_region.keys, bnk.KeyRegion(velocities)))

    key_regions = bnk.region_table(key_parts)
    return None if key_regions is None else bnk.Instrument(key_regions)


def _stored_regions(instrument: bnk.Instrument | None) -> list[tuple[Area, bnk.VelocityRegion]]:
    if instrument is None:
        return []

    return [
        ((keys, velocities), region)
        for keys, key_region in table_parts(instrument.key_regions)
        for velocities, region in table_parts(key_region.velocity_regions)
    ]


def _velocity_region(
    instrument: Instrument, wave_ids: list[WaveId], replaced: bnk.VelocityRegion | None
) -> bnk.VelocityRegion:
    if not 0 <= instrument.wave < len(wave_ids):
        raise ValueError(f"bank has no wave at index {instrument.wave!r}")

    curve = AdshrCurve(
        attack=instrument.attack,
        decay=instrument.decay,
        sustain=instrument.sustain,
        hold=instrument.hold,
        release=instrument.release,
    )
    region = bnk.VelocityRegion(
        wave_id=replace(wave_ids[instrument.wave]),
        original_key=instrument.original_key,
        volume=instrument.volume,
        pan=instrument.pan,
        surround_pan=instrument.surround_pan,
        pitch=instrument.tune,
        ignore_note_off=instrument.ignores_note_off,
        key_group=instrument.alternate_assign,
        interpolation_type=instrument.interpolation,
        adshr_curve=curve,
    )
    if replaced is not None:
        region.options = replaced.options | needed_options(region, bnk.VELOCITY_REGION_FIELDS)

    return region


def wave_sound_entries(contents: object) -> list[wsd.WaveSound] | None:
    return contents.wave_sounds if isinstance(contents, wsd.WaveSoundSet) else None


def empty_wave_sound_data(target: Target) -> tuple[bytes, bytes | None]:
    version = target.version(FileKind.WAVE_SOUND)
    return wsd.write(wsd.WaveSoundSet([], target.platform, version)), None


def wave_sound_data_of(data: wsd.WaveSoundSet, waves: Waves) -> WaveSoundData:
    wave_ids = wsd.wave_ids_of(data)
    filtered = wsd.FILTERS.available_in(data.version)
    entries = []
    for wave_sound in data.wave_sounds:
        note = wave_sound.notes[0] if wave_sound.notes else None
        if note is None or not _plays(note.wave_id):
            entries.append(WaveSoundEntry(None))
            continue

        info = wave_sound.info
        curve = info.adshr_curve
        envelope = (curve.attack, curve.hold, curve.decay, curve.sustain, curve.release)
        entry = WaveSoundEntry(
            wave=wave_ids.add(note.wave_id),
            envelope=envelope,
            pitch=info.pitch,
            pan=info.pan,
            surround_pan=info.surround_pan,
            main_send=info.main_send,
            fx_sends=tuple(info.fx_send),
        )
        if filtered:
            entry = replace(entry, lpf_freq=info.lpf_freq, biquad_type=info.biquad_type, biquad_value=info.biquad_value)

        entries.append(entry)

    return WaveSoundData(entries, waves)


def sequence_of(sequence: seq.Sequence) -> bytecode.Sequence:
    labels = {label.name: label.offset for label in sequence.labels}
    language = seq_language(family_of(sequence.platform))
    return language.decode(sequence.sequence_data, labels)


def write_sequence(sequence: AnySequence, target: Target) -> bytes:
    platform = target.platform
    language = seq_language(target.family)
    if not isinstance(sequence, bytecode.Sequence) or not language.takes(sequence):
        raise WriteError(f"cannot store sequence dialect {sequence.dialect.name!r} in a {platform.value} sequence")

    code, offsets = language.encode(sequence)
    labels = [seq.Label(name, offset) for name, offset in offsets.items()]
    version = target.version(FileKind.SEQUENCE)
    return seq.write(seq.Sequence(code, labels, platform, version))


LooseStream = stm.Stream | aac.AdtsFile | nxopus.OpusFile


def stream_of(stream: LooseStream) -> Stream:
    if isinstance(stream, aac.AdtsFile):
        audio = aac.decode(stream.data, aac.NINTENDOWARE_ENCODER_DELAY)
        return Stream(audio, stereo_pairs(audio.channel_count))

    if isinstance(stream, nxopus.OpusFile):
        opus = nxopus.read(stream.data)
        audio = nxopus.decode(opus, sample_count=nxopus.sample_count(opus))
        return Stream(audio, stereo_pairs(audio.channel_count))

    return Stream(decode_stream(stream), stream_tracks(stream))


def stream_tracks(stream: LooseStream) -> list[StreamTrack]:
    if isinstance(stream, aac.AdtsFile):
        return stereo_pairs(aac.info(stream.data).channel_count)

    if isinstance(stream, nxopus.OpusFile):
        return stereo_pairs(nxopus.read_header(stream.data).channels)

    if stream.tracks is None:
        return stereo_pairs(len(stream.channels))

    return [
        StreamTrack(
            tuple(track.global_channel_index_table),
            track.volume,
            track.pan,
            surround_pan=track.span,
            surround_mode=track.flags,
        )
        for track in stream.tracks
    ]


def stream_layout(data: Buffer) -> StreamLayout:
    stream = stm.read(data)
    tracks = None if stream.tracks is None else stream_tracks(stream)
    family = family_of(stream.platform)
    return StreamLayout(family, stream.platform, len(stream.channels), tracks)


def keep_channels(stream: stm.Stream, channels: Sequence[int]) -> stm.Stream:
    return stm.keep_channels(stream, channels)


def stream_timing(stream: LooseStream) -> StreamTiming:
    if isinstance(stream, aac.AdtsFile):
        found = aac.info(stream.data, aac.NINTENDOWARE_ENCODER_DELAY)
        return StreamTiming(found.sample_rate, found.sample_count, None)

    if isinstance(stream, nxopus.OpusFile):
        opus = nxopus.read(stream.data)
        return StreamTiming(nxopus.RATE, nxopus.sample_count(opus), opus.loop)

    info = stream.info
    loop = (info.loop_start, info.frame_count) if info.is_loop else None
    return StreamTiming(info.sample_rate, info.frame_count, loop)


def stream_summary(data: Buffer) -> StreamSummary:
    # stm.read() reads the headers and only takes views of the samples
    stream = stm.read(data)
    return StreamSummary(stream_timing(stream), len(stream_tracks(stream)), len(stream.regions))
