from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from functools import partial
from itertools import pairwise
from typing import NamedTuple

from pysar_core.binary import Buffer
from pysar_core.codec import dsp_adpcm
from pysar_core.codec.audio import Audio
from pysar_core.codec.nw4r import (
    address_of_sample,
    decode_stream,
    decode_wave,
    embedded_wave,
    encode_wave,
    pack_waves,
    stored_sample_count,
    stream_sample_count,
    wave_loop,
    wave_sample_count,
)
from pysar_core.errors import WriteError
from pysar_core.formats import FileKind
from pysar_core.formats.nw4r import beta, rbnk, rseq, rstm, rwar, rwav, rwsd
from pysar_core.formats.nw4r.adpcm import AdpcmLoopParam
from pysar_core.formats.nw4r.file_layout import HAS_SECTION_TABLE
from pysar_core.formats.nw4r.rbnk import (
    BETA_RANGE_KEYS,
    INSTRUMENT_VOLUMES,
    NOTE_OFF_TYPE_IGNORE,
    NOTE_OFF_TYPE_RELEASE,
    IndexTable,
    InstParam,
    RangeTable,
    Rbnk,
    Region,
)
from pysar_core.formats.nw4r.rseq import Label, Rseq
from pysar_core.formats.nw4r.rstm import HEAD_TABLES, Rstm, TrackInfoEx
from pysar_core.formats.nw4r.rwav import WaveInfo
from pysar_core.formats.nw4r.rwsd import NOTE_PARAMS, SENDS, NoteInfo, Rwsd, Wsd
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
    overlap,
)
from pysar_core.sounds.programs import check_bank_programs, with_instruments
from pysar_core.sounds.streams import (
    Stream,
    StreamLayout,
    StreamTiming,
    StreamTrack,
    stereo_pairs,
)
from pysar_core.sounds.wave_sounds import WaveSoundData, WaveSoundEntry
from pysar_core.sounds.waves import (
    DSP_ADPCM,
    DecodedCache,
    FileWaves,
    WaveReference,
    Waves,
    WaveSummary,
    check_loop,
)
from pysar_core.versions import Feature, Version


Part = tuple[range, Region | None]
WAVE_SOUND_ENTRY = Wsd

HIGHEST_VELOCITY = ALL_VALUES[-1]

INSTRUMENT_SETTINGS: dict[str, tuple[Feature, str]] = {
    "hold": (HAS_SECTION_TABLE, "envelope holds"),
    "ignores_note_off": (HAS_SECTION_TABLE, "note off types"),
    "alternate_assign": (HAS_SECTION_TABLE, "alternate assignments"),
    "volume": (INSTRUMENT_VOLUMES, "instrument volumes"),
    "tune": (INSTRUMENT_VOLUMES, "instrument tunes"),
}


class RwavWaves(FileWaves[rwav.Rwav]):
    def __init__(self, files: Sequence[Buffer]) -> None:
        super().__init__(files, rwav.read, decode_wave, _rwav_summary)


def _rwav_summary(wave: rwav.Rwav) -> WaveSummary:
    return _summary(wave.info)


class EmbeddedWaves:
    def __init__(self, infos: Sequence[WaveInfo], samples: Buffer) -> None:
        self._infos = infos
        self._samples = samples
        self._decoded = DecodedCache()

    def __len__(self) -> int:
        return len(self._infos)

    def summary(self, index: int) -> WaveSummary:
        return _summary(self._infos[index])

    def audio(self, index: int) -> Audio:
        audio = self._decoded.get(index)
        if audio is None:
            audio = decode_wave(embedded_wave(self._infos[index], self._samples))
            self._decoded[index] = audio

        return audio


def waves_of(contents: Rbnk | Rwsd, stored: Buffer | rwar.Rwar) -> Waves:
    if isinstance(stored, rwar.Rwar):
        return RwavWaves(list(stored.waves))

    if contents.waves is not None:
        return EmbeddedWaves(contents.waves, stored)

    return RwavWaves(rwar.read(stored).waves)


def wave_references(contents: object) -> list[InstParam | NoteInfo]:
    if isinstance(contents, Rbnk):
        return [param for region in contents.instruments for param in _params(region)]

    if isinstance(contents, Rwsd):
        return [note for entry in contents.wsds for note in entry.notes]

    return []


def named_wave_archive(reference: WaveReference) -> None:
    return None


def _params(region: Region | None) -> Iterator[InstParam]:
    if isinstance(region, InstParam):
        yield region
    elif region is not None:
        for part in region.regions:
            yield from _params(part)


def _summary(info: WaveInfo) -> WaveSummary:
    sample_count = wave_sample_count(info)
    loops = bool(info.loop_flag)
    return WaveSummary(info.sample_rate, sample_count, len(info.channels), loops)


#
# Banks
#


def bank_instruments(contents: object) -> list[Region | None] | None:
    return contents.instruments if isinstance(contents, Rbnk) else None


def bank_of(bank: Rbnk, waves: Waves) -> Bank:
    has_volume = INSTRUMENT_VOLUMES.available_in(bank.version)
    defaults = Instrument(0)

    def instrument_of(param: InstParam) -> Instrument | None:
        if not 0 <= param.wave_index < len(waves):
            return None

        return Instrument(
            wave=param.wave_index,
            attack=param.attack,
            hold=param.hold,
            decay=param.decay,
            sustain=param.sustain,
            release=param.release,
            original_key=param.original_key,
            tune=param.tune if has_volume else defaults.tune,
            volume=param.volume if has_volume else defaults.volume,
            pan=param.pan,
            ignores_note_off=param.note_off_type == NOTE_OFF_TYPE_IGNORE,
            alternate_assign=param.alternate_assign,
        )

    programs = []
    for region in bank.instruments:
        key_regions = []
        # The first split is by key and the second by velocity. Like the game,
        # nothing looks into tables nested deeper.
        for keys, key_part in _splits(region):
            velocity_regions = []
            for velocities, part in _splits(key_part):
                found = instrument_of(part) if isinstance(part, InstParam) else None
                if found is not None:
                    velocity_regions.append(VelocityRegion(velocities, found))

            if velocity_regions:
                key_regions.append(KeyRegion(keys, tuple(velocity_regions)))

        programs.append(tuple(key_regions) or None)

    kinds = [_kind_of(region, bank.version) for region in bank.instruments]
    return Bank(programs, waves, kinds)


def program_kind(contents: Rbnk, number: int) -> ProgramKind | None:
    instruments = contents.instruments
    region = instruments[number] if 0 <= number < len(instruments) else None
    return _kind_of(region, contents.version)


def _kind_of(region: Region | None, version: Version) -> ProgramKind | None:
    if region is None:
        return None

    if isinstance(region, InstParam):
        return ProgramKind.SINGLE

    if not HAS_SECTION_TABLE.available_in(version):
        if isinstance(region, IndexTable):
            return ProgramKind.DRUM_SET

        return ProgramKind.KEY_SPLIT

    played = [(keys, part) for keys, part in _splits(region) if part is not None]
    if len(played) == 1 and played[0][0] == ALL_VALUES:
        if isinstance(played[0][1], InstParam):
            return ProgramKind.SINGLE

        return ProgramKind.VELOCITY_SPLIT

    return ProgramKind.KEY_REGIONS


def write_bank(
    bank: Bank,
    target: Target,
    *,
    sample_format: int = DSP_ADPCM,
    closely: bool = False,
) -> BankFiles:
    check_bank_programs(bank)
    version = target.version(FileKind.BANK)
    programs, warnings, close = _playable_programs(bank.programs, version)
    audio, mono_warnings = _playable_audio(bank.waves, version)
    warnings += mono_warnings

    contents = bank_file(programs, version)
    waves = [
        encode_wave(item, sample_format=sample_format, closely=closely)
        for item in audio
    ]
    if not rbnk.WAVE_ARCHIVES.available_in(version):
        contents.waves, samples = pack_waves(waves)
        return BankFiles(rbnk.write(contents), samples, warnings, close)

    for wave in waves:
        wave.version = target.version(FileKind.WAVE)

    wave_files: list[bytes | memoryview] = [rwav.write(wave) for wave in waves]
    wave_archive = rwar.Rwar(wave_files, target.version(FileKind.WAVE_ARCHIVE))
    return BankFiles(rbnk.write(contents), rwar.write(wave_archive), warnings, close)


def bank_file(programs: Sequence[Program | None], version: Version) -> Rbnk:
    instruments = [_region_of(program, version) for program in programs]
    return Rbnk(instruments, version=version)


def program_region(program: Program | None, version: Version, kind: ProgramKind | None = None) -> Region | None:
    for change in _changes(version):
        if program is not None and change.apply(program) != program:
            raise WriteError(f"RBNK version {version} banks {change.cant}.")

    return _region_of(program, version, kind)


def stored_region(
    program: Program | None,
    bank: Rbnk,
    contents: Rbnk,
    kind: ProgramKind | None = None,
) -> Region | None:
    return program_region(program, contents.version, kind)


def zone_areas(contents: Rbnk, number: int) -> list[Area]:
    instruments = contents.instruments
    region = instruments[number] if 0 <= number < len(instruments) else None
    return region_areas(region)


def region_areas(region: Region | None) -> list[Area]:
    return _areas(region, ALL_VALUES, ALL_VALUES, by_key=True)


def _areas(region: Region | None, keys: range, velocities: range, *, by_key: bool) -> list[Area]:
    if region is None:
        return []

    if isinstance(region, InstParam):
        return [(keys, velocities)]

    areas = []
    for span, part in zip(_spans(region), region.regions, strict=True):
        if by_key and overlap(keys, span):
            areas += _areas(part, overlap(keys, span), velocities, by_key=False)
        elif not by_key and overlap(velocities, span):
            areas += _areas(part, keys, overlap(velocities, span), by_key=True)

    return areas


def _spans(table: RangeTable | IndexTable) -> list[range]:
    if isinstance(table, RangeTable):
        lows = [ALL_VALUES.start, *(key + 1 for key in table.keys[:-1])]
        return [range(low, key + 1) for low, key in zip(lows, table.keys, strict=True)]

    return [
        range(table.min + index, table.min + index + 1)
        for index in range(len(table.regions))
    ]


def _region_of(program: Program | None, version: Version, kind: ProgramKind | None = None) -> Region | None:
    key_parts: list[Part] = []
    for key_region in program or ():
        velocity_parts: list[Part] = [
            (region.velocities, _inst_param(region.instrument))
            for region in key_region.velocities
        ]
        key_parts.append((key_region.keys, _table(velocity_parts)))

    if HAS_SECTION_TABLE.available_in(version):
        return _table(key_parts)

    return _beta_table(key_parts, kind)


def _splits(region: Region | None) -> list[Part]:
    # A region that isn't a table covers every value. Neighbouring values with
    # equal regions come as one part.
    if isinstance(region, IndexTable):
        first = region.min
        covered = [
            range(first + index, first + index + 1)
            for index in range(len(region.regions))
        ]
    elif isinstance(region, RangeTable):
        # A region of a range table covers the values up to its key that the
        # regions before it don't.
        covered = []
        first = 0
        for key in region.keys:
            covered.append(range(first, key + 1))
            first = max(first, key + 1)
    else:
        return [(ALL_VALUES, region)]

    parts: list[Part] = []
    for values, part in zip(covered, region.regions, strict=True):
        if not values:
            continue

        if parts and parts[-1][1] == part and parts[-1][0].stop == values.start:
            parts[-1] = (range(parts[-1][0].start, values.stop), part)
        else:
            parts.append((values, part))

    return parts


def _table(parts: list[Part]) -> Region | None:
    filled: list[Part] = []
    first = ALL_VALUES.start
    for values, region in parts:
        if values.start > first:
            filled.append((range(first, values.start), None))

        filled.append((values, region))
        first = values.stop

    if not filled:
        return None

    values, region = filled[0]
    if len(filled) == 1 and values == ALL_VALUES and isinstance(region, InstParam):
        return region

    keys = [values.stop - 1 for values, _ in filled]
    return RangeTable(keys, [region for _, region in filled])


def _beta_table(parts: list[Part], kind: ProgramKind | None = None) -> Region | None:
    if any(isinstance(region, RangeTable) for _, region in parts):
        raise WriteError("Banks of the beta layout can't split keys by velocity.")

    if not parts:
        return None

    covered = [values for values, _ in parts]
    first, last = covered[0], covered[-1]
    gapless = all(before.stop == after.start for before, after in pairwise(covered))
    covers_all = first.start == ALL_VALUES.start and last.stop == ALL_VALUES.stop
    ranges = gapless and covers_all and len(parts) <= BETA_RANGE_KEYS
    split = kind is ProgramKind.KEY_SPLIT and ranges
    if len(parts) == 1 and first == ALL_VALUES and not split:
        return parts[0][1]

    if ranges and kind is not ProgramKind.DRUM_SET:
        keys = [values.stop - 1 for values in covered]
        return RangeTable(keys, [region for _, region in parts])

    # Keys between the parts get None, which the beta layout can't store
    by_key = {key: region for values, region in parts for key in values}
    regions = [by_key.get(key) for key in range(first.start, last.stop)]
    return IndexTable(first.start, regions)


def _inst_param(instrument: Instrument) -> InstParam:
    ignores = instrument.ignores_note_off
    return InstParam(
        wave_index=instrument.wave,
        attack=instrument.attack,
        decay=instrument.decay,
        sustain=instrument.sustain,
        release=instrument.release,
        hold=instrument.hold,
        note_off_type=NOTE_OFF_TYPE_IGNORE if ignores else NOTE_OFF_TYPE_RELEASE,
        alternate_assign=instrument.alternate_assign,
        original_key=instrument.original_key,
        volume=instrument.volume,
        pan=instrument.pan,
        tune=instrument.tune,
    )


#
# What older banks play
#


class _Change(NamedTuple):
    apply: Callable[[Program], Program]
    cant: str
    instead: str
    close: bool = True


def _changes(version: Version) -> list[_Change]:
    changes = []
    if not HAS_SECTION_TABLE.available_in(version):
        changes += [
            _Change(
                _at_highest_velocity,
                "can't split keys by velocity",
                f"play what velocity {HIGHEST_VELOCITY} plays at every velocity",
            ),
            _Change(
                _without_gaps,
                "can't leave keys between others empty",
                "play the instruments of the keys above them there",
                close=False,
            ),
        ]

    unplayed = {
        name: label
        for name, (feature, label) in INSTRUMENT_SETTINGS.items()
        if not feature.available_in(version)
    }
    if unplayed:
        defaults = partial(_with_defaults, names=list(unplayed))
        names = _in_words(list(unplayed.values()))
        changes.append(
            _Change(defaults, f"don't play {names}", "play the defaults", close=False)
        )

    return changes


def _playable_programs(programs: Sequence[Program | None], version: Version) -> tuple[list[Program | None], list[str], bool]:
    playable = list(programs)
    warnings = []
    close = True
    for change in _changes(version):
        changed = []
        for number, program in enumerate(playable):
            if program is not None:
                playable[number] = change.apply(program)
                if playable[number] != program:
                    changed.append(str(number))

        if changed:
            outcome = f"{change.cant}, so these programs {change.instead}"
            message = f"RBNK version {version} banks {outcome}"
            warnings.append(f"{message}: {', '.join(changed)}")
            close = close and change.close

    return playable, warnings, close


def _at_highest_velocity(program: Program) -> Program:
    # Keys that play nothing at velocity 127 play nothing at all.
    key_regions = []
    for key_region in program:
        for region in key_region.velocities:
            if HIGHEST_VELOCITY in region.velocities:
                whole = VelocityRegion(ALL_VALUES, region.instrument)
                key_regions.append(KeyRegion(key_region.keys, (whole,)))

    return tuple(key_regions)


def _without_gaps(program: Program) -> Program:
    # Only the keys between two regions are filled, the ones before the first
    # and after the last stay empty.
    key_regions = list(program)
    for index, (before, after) in enumerate(pairwise(program), start=1):
        if before.keys.stop < after.keys.start:
            keys = range(before.keys.stop, after.keys.stop)
            key_regions[index] = KeyRegion(keys, after.velocities)

    return tuple(key_regions)


def _with_defaults(program: Program, names: list[str]) -> Program:
    defaults = Instrument(0)
    settings = {name: getattr(defaults, name) for name in names}
    return with_instruments(program, lambda instrument: replace(instrument, **settings))


def _playable_audio(waves: Waves, version: Version) -> tuple[list[Audio], list[str]]:
    # Banks of version 0.1 only have mono waves, so stereo ones keep their left
    # channel.
    audio = [waves.audio(index) for index in range(len(waves))]
    if beta.WAVE_CHANNELS.available_in(version):
        return audio, []

    stereo = [str(index) for index, item in enumerate(audio) if item.channel_count > 1]
    if not stereo:
        return audio, []

    mono = [Audio(item.channels[:1], item.sample_rate, item.loop) for item in audio]
    message = f"RBNK version {version} banks only have mono waves"
    outcome = "so these waves play their left channel only"
    return mono, [f"{message}, {outcome}: {', '.join(stereo)}"]


def _in_words(items: list[str]) -> str:
    if len(items) == 1:
        return items[0]

    return f"{', '.join(items[:-1])} and {items[-1]}"


#
# Sequences, wave sounds and streams
#


def wave_audio(wave: rwav.Rwav) -> Audio:
    return decode_wave(wave)


def wave_timing(wave: rwav.Rwav) -> StreamTiming:
    info = wave.info
    return StreamTiming(info.sample_rate, wave_sample_count(info), wave_loop(info))


def wave_encoding(wave: rwav.Rwav) -> tuple[int, int]:
    return wave.info.format, len(wave.info.channels)


def wave_platform(data: Buffer) -> tuple[Family, Platform]:
    rwav.read(data)
    return Family.NW4R, Platform.WII


def wave_with_loop(data: Buffer, loop: tuple[int, int] | None) -> bytes:
    wave = rwav.read(data)
    info = wave.info

    stored = stored_sample_count(wave)
    if loop is not None:
        start, end = loop
    else:
        start, end = 0, wave_sample_count(info)

    check_loop(start, end, stored)
    info.loop_flag = loop is not None
    info.loop_start = address_of_sample(info.format, start)
    info.loop_end = address_of_sample(info.format, end - 1)

    for channel in info.channels:
        params = channel.adpcm_param_set
        if params is None:
            continue

        param = params.adpcm_param
        samples = wave.data[channel.channel_data_offset :]
        state = dsp_adpcm.state_at(
            samples, param.coef, start, hist1=param.yn1, hist2=param.yn2
        )
        params.adpcm_loop_param = AdpcmLoopParam(
            loop_pred_scale=state.predictor_scale,
            loop_yn1=state.hist1,
            loop_yn2=state.hist2,
        )

    return rwav.write(wave)


def archive_waves(wave_archive: rwar.Rwar) -> Waves:
    return RwavWaves(wave_archive.waves)


def wave_archive_files(contents: object) -> list[bytes | memoryview] | None:
    return contents.waves if isinstance(contents, rwar.Rwar) else None


def wave_file(stored: Buffer) -> bytes:
    return bytes(stored)


def empty_wave_archive(target: Target) -> bytes:
    return rwar.write(rwar.Rwar([], target.version(FileKind.WAVE_ARCHIVE)))


def archived_wave(wave: Buffer) -> bytes:
    return bytes(wave)


def sequence_of(sequence: Rseq) -> bytecode.Sequence:
    labels = {label.name: label.offset for label in sequence.labels}
    return seq_language(Family.NW4R).decode(sequence.sequence_data, labels)


def write_sequence(sequence: AnySequence, target: Target) -> bytes:
    language = seq_language(Family.NW4R)
    if not isinstance(sequence, bytecode.Sequence) or not language.takes(sequence):
        raise WriteError(f"The {sequence.dialect.name} dialect can't be stored as Wii sequences.")

    code, offsets = language.encode(sequence)
    labels = [Label(name, offset) for name, offset in offsets.items()]
    return rseq.write(Rseq(code, labels, target.version(FileKind.SEQUENCE)))


def wave_sound_entries(contents: object) -> list[Wsd] | None:
    return contents.wsds if isinstance(contents, Rwsd) else None


def empty_wave_sound_data(target: Target) -> tuple[bytes, bytes | None]:
    version = target.version(FileKind.WAVE_SOUND)
    if not rwsd.WAVE_ARCHIVES.available_in(version):
        return rwsd.write(Rwsd([], [], version)), b""

    empty = rwar.Rwar([], target.version(FileKind.WAVE_ARCHIVE))
    return rwsd.write(Rwsd([], None, version)), rwar.write(empty)


def wave_sound_data_of(data: Rwsd, waves: Waves) -> WaveSoundData:
    defaults = WaveSoundEntry(None)
    has_note_params = NOTE_PARAMS.available_in(data.version)
    has_sends = SENDS.available_in(data.version)

    entries = []
    for wsd in data.wsds:
        # Without a note or its wave, the game doesn't play the entry
        note = wsd.notes[0] if wsd.notes else None
        if note is None or not 0 <= note.wave_index < len(waves):
            entries.append(defaults)
            continue

        info = wsd.info
        envelope = (note.attack, note.hold, note.decay, note.sustain, note.release)
        entry = WaveSoundEntry(wave=note.wave_index, envelope=envelope)
        if has_note_params:
            entry = replace(
                entry, pitch=info.pitch, pan=info.pan, surround_pan=info.surround_pan
            )

        if has_sends:
            fx_sends = (info.fx_send_a, info.fx_send_b, info.fx_send_c)
            entry = replace(entry, main_send=info.main_send, fx_sends=fx_sends)

        entries.append(entry)

    return WaveSoundData(entries, waves)


def stream_of(stream: Rstm) -> Stream:
    return Stream(decode_stream(stream), stream_tracks(stream))


def stream_tracks(stream: Rstm) -> list[StreamTrack]:
    # Streams before version 1.0 have no tracks, and play their channels in
    # stereo pairs, like the tracks of new streams
    if not HEAD_TABLES.available_in(stream.version):
        return stereo_pairs(stream.channel_count)

    tracks = []
    for track in stream.tracks:
        channels = tuple(track.channel_index_table)
        if isinstance(track, TrackInfoEx):
            tracks.append(StreamTrack(channels, track.volume, track.pan))
        else:
            tracks.append(StreamTrack(channels))

    return tracks


def stream_layout(data: Buffer) -> StreamLayout:
    stream = rstm.read(data)
    tracks = stream_tracks(stream)
    return StreamLayout(Family.NW4R, Platform.WII, stream.channel_count, tracks)


def keep_channels(stream: Rstm, channels: Sequence[int]) -> Rstm:
    return rstm.keep_channels(stream, channels)


def stream_timing(stream: Rstm) -> StreamTiming:
    info = stream.info
    sample_count = stream_sample_count(stream)
    loop = (info.loop_start, sample_count) if info.loop_flag else None
    return StreamTiming(info.sample_rate, sample_count, loop)
