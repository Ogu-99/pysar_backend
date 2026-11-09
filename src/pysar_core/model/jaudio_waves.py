"""Edit JAudio1 and JAudio2 wave records together with their AW sample data.

The wave system holds metadata separately from encoded samples. Edits rebuild both resources as one undoable operation.
Wave IDs remain stable so existing bank programs keep their references.
"""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from pysar_core.binary import align_up
from pysar_core.codec import afc as afc_codec
from pysar_core.codec import pcm
from pysar_core.codec.audio import Audio, SampleArray
from pysar_core.convert.encoding import AudioSource, Loop, SampleFormat, audio_of
from pysar_core.errors import EditError, NotFoundError, PysarCoreError, UnsupportedError
from pysar_core.formats.jaudio import wsys
from pysar_core.formats.jaudio.common import ALIGNMENT
from pysar_core.model import provenance, wave_systems
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.edit_checks import check_references_to
from pysar_core.model.files import Serialized, SoundFile, WaveArchive
from pysar_core.model.items import describe
from pysar_core.platform import Family
from pysar_core.quality import Quality

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

_SAMPLE_FORMATS = {
    SampleFormat.PCM16: wsys.FORMAT_PCM16,
    SampleFormat.PCM8: wsys.FORMAT_PCM8,
    # The generic console ADPCM choice uses AFC for JAudio wave records.
    SampleFormat.DSP_ADPCM: wsys.FORMAT_ADPCM4,
}
_RECORD_FORMATS = frozenset({wsys.FORMAT_ADPCM4, wsys.FORMAT_ADPCM2, wsys.FORMAT_PCM8, wsys.FORMAT_PCM16})
NEW_BASE_KEY = 60
# Empty records use the family-specific words found in Luigi's Mansion and Super Mario Galaxy.
_RECORD_WORDS = {Family.JAUDIO1: 0x000E000E, Family.JAUDIO2: 0x18}
MAX_WAVE_ID = 0xFFFF
_PCM_SIZES = {wsys.FORMAT_PCM16: 2, wsys.FORMAT_PCM8: 1}


@dataclass(frozen=True, slots=True)
class WavePlace:
    """Locate an editable group in a separately parsed wave system."""

    system_file: SoundFile
    system: wsys.Wsys
    group: int

    @property
    def records(self) -> list[wsys.Wave]:
        return self.system.groups[self.group].waves


def wave_place(archive: "SoundArchive", wave_archive: WaveArchive) -> WavePlace:
    """Read the single wave-system group naming an archive. Shared groups are not editable."""
    check_references_to(archive, wave_archive)
    if not capabilities_of(archive).wave_systems:
        named = archive.family.display_name
        raise UnsupportedError(f"cannot edit AW wave records for family {named!r}")

    groups = wave_systems.naming_groups(archive, wave_archive)
    what = describe(wave_archive)
    if not groups:
        raise EditError(f"cannot edit {what} because no wave system names it")

    if len(groups) > 1:
        raise UnsupportedError(f"cannot edit {what} shared by {len(groups)!r} wave system groups")

    system_file, group = groups[0]
    try:
        system = wsys.read(Serialized().data(system_file))
    except PysarCoreError as error:
        raise EditError(f"cannot read the wave system of {what}") from error

    if group >= len(system.scenes):
        raise EditError(f"wave system of {what} has no scene for group {group!r}")

    return WavePlace(system_file, system, group)


def wave_id(archive: "SoundArchive", wave_archive: WaveArchive, index: int) -> int:
    """Return the stable wave ID assigned to an archive index."""
    place = wave_place(archive, wave_archive)
    _check_index(place, wave_archive, index)
    return place.system.scenes[place.group].cdf[index].wave_id


def replace_wave(
    archive: "SoundArchive",
    wave_archive: WaveArchive,
    index: int,
    source: AudioSource,
    *,
    loop: Loop = True,
    sample_format: SampleFormat | int | None = None,
    quality: Quality = Quality.CONSOLE,
    base_key: int | None = None,
) -> None:
    """Encode replacement audio and update its wave record in one history edit."""
    place = wave_place(archive, wave_archive)
    _check_index(place, wave_archive, index)
    old = place.records[index]
    wave_format = _record_format(sample_format, old.wave_format)
    audio = audio_of(source, loop, quality)
    record, data = _encoded(archive.family, old, audio, wave_format, quality, base_key)
    stored = _held(wave_archive)
    new_data, offsets = _placed(stored, place.records, index, data)
    records = [replace(record if at == index else each, offset=offsets[at]) for at, each in enumerate(place.records)]
    with archive.history.edit(f"Replace wave {index} of {describe(wave_archive)}"):
        _store(archive, place, wave_archive, records, new_data)


@dataclass(frozen=True, slots=True)
class EncodedWave:
    """Samples encoded for a wave system with the record fields they set. add_encoded_wave() stores them.

    base_key None keeps the base key of the record the wave system's new records copy.
    """

    record: wsys.Wave
    data: bytes
    base_key: int | None


# The record fields encoding sets. Others come from the wave system's records.
ENCODED_FIELDS = (
    "wave_format",
    "sample_rate",
    "length",
    "loop_flag",
    "loop_start",
    "loop_end",
    "sample_count",
    "last",
    "penult",
)


def encode_wave(
    family: Family,
    source: AudioSource,
    *,
    loop: Loop = True,
    sample_format: SampleFormat | int | None = None,
    quality: Quality = Quality.CONSOLE,
    base_key: int | None = None,
) -> EncodedWave:
    """Encode audio for a wave system of a family. This reads no archive, so it can run outside its lock."""
    wave_format = _record_format(sample_format, wsys.FORMAT_ADPCM4)
    audio = audio_of(source, loop, quality)
    record, data = _encoded(family, wsys.Wave(), audio, wave_format, quality, base_key)
    return EncodedWave(record, data, base_key)


def add_wave(
    archive: "SoundArchive",
    wave_archive: WaveArchive,
    source: AudioSource,
    *,
    loop: Loop = True,
    sample_format: SampleFormat | int | None = None,
    quality: Quality = Quality.CONSOLE,
    base_key: int | None = None,
) -> int:
    """Append encoded audio with an unused wave ID and return its archive index."""
    encoded = encode_wave(
        archive.family, source, loop=loop, sample_format=sample_format, quality=quality, base_key=base_key
    )
    return add_encoded_wave(archive, wave_archive, encoded)


def add_encoded_wave(archive: "SoundArchive", wave_archive: WaveArchive, encoded: EncodedWave) -> int:
    """Append an encode_wave() result with an unused wave ID and return its archive index."""
    place = wave_place(archive, wave_archive)
    system = place.system
    scene = system.scenes[place.group]
    ids = {each.wave_id for each in _wave_ids(system)}
    new_id = max(ids, default=-1) + 1
    if new_id > MAX_WAVE_ID:
        new_id = next((number for number in range(MAX_WAVE_ID + 1) if number not in ids), -1)
    if new_id < 0:
        raise EditError(f"wave system of {describe(wave_archive)} has no free wave ID")

    record = _with_encoding(_template(archive, place), encoded.record, encoded.base_key)
    data = encoded.data
    stored = _held(wave_archive) if place.records else b""
    offset = align_up(len(stored), ALIGNMENT)
    padded = bytes(stored).ljust(offset, b"\0") + data
    new_data = padded.ljust(align_up(len(padded), ALIGNMENT), b"\0")
    records = [*place.records, replace(record, offset=offset)]
    last = scene.cdf[-1] if scene.cdf else wsys.WaveId()
    scene_ids = [*scene.cdf, replace(last, group_index=place.group, wave_id=new_id)]
    index = len(records) - 1
    with archive.history.edit(f"Add a wave to {describe(wave_archive)}"):
        _store(archive, place, wave_archive, records, new_data, scene_ids, new_id)
        provenance.mark_wave(archive, wave_archive, index)

    return index


def _with_encoding(template: wsys.Wave, encoded: wsys.Wave, base_key: int | None) -> wsys.Wave:
    fields = {name: getattr(encoded, name) for name in ENCODED_FIELDS}
    return replace(template, **fields, base_key=template.base_key if base_key is None else base_key)


def set_wave_loop(archive: "SoundArchive", wave_archive: WaveArchive, index: int, loop: tuple[int, int] | None) -> None:
    """Change loop metadata and decoder history without re-encoding samples.

    Args:
        loop: Start-inclusive and end-exclusive sample-frame indices. None disables looping.
    """
    place = wave_place(archive, wave_archive)
    _check_index(place, wave_archive, index)
    old = place.records[index]
    stored = _held(wave_archive)
    data = memoryview(stored)[old.offset : old.offset + old.length]
    available = min(old.sample_count, _samples_in(old.wave_format, len(data)))
    if loop is None:
        record = replace(old, loop_flag=0, loop_start=0, loop_end=available, sample_count=available, last=0, penult=0)
    else:
        start, end = loop
        if not 0 <= start < end <= available:
            raise EditError(f"loop {loop!r} is outside wave {index!r} with {available!r} samples")

        last, penult = _history(old.wave_format, data, start)
        record = replace(old, loop_flag=wsys.LOOPS, loop_start=start, loop_end=end, last=last, penult=penult)

    records = [record if at == index else each for at, each in enumerate(place.records)]
    what = f"wave {index} of {describe(wave_archive)}"
    with archive.history.edit(f"Change the loop of {what}"):
        _store(archive, place, wave_archive, records, None)


def _record_format(sample_format: SampleFormat | int | None, default: int) -> int:
    if sample_format is None:
        return default

    if isinstance(sample_format, SampleFormat):
        found = _SAMPLE_FORMATS.get(sample_format)
        if found is None:
            raise UnsupportedError(f"unsupported JAudio wave sample format {sample_format.name!r}")

        return found

    if sample_format not in _RECORD_FORMATS:
        raise UnsupportedError(f"unsupported JAudio wave format {sample_format!r}")

    return sample_format


def _cuts_after_loop(family: Family) -> bool:
    return family is not Family.JAUDIO1


def _encoded(
    family: Family, template: wsys.Wave, audio: Audio, wave_format: int, quality: Quality, base_key: int | None
) -> tuple[wsys.Wave, bytes]:
    try:
        audio.check()
    except ValueError as error:
        raise EditError("cannot encode invalid wave audio") from error

    count = audio.sample_count
    if not count:
        raise EditError("a wave requires at least one sample")

    if base_key is not None and not 0 <= base_key <= 127:
        raise EditError(f"wave base key must be 0-127, got {base_key!r}")

    samples: SampleArray = _mono(audio)
    loop = audio.loop
    if loop is not None and _cuts_after_loop(family):
        samples = samples[: loop[1]]

    loop_start = None if loop is None else loop[0]
    closely = quality is Quality.BEST
    try:
        encoded = afc_codec.encode_wave(samples, wave_format, loop_start=loop_start, closely=closely)
    except ValueError as error:
        raise EditError(f"cannot encode wave format {wave_format!r}") from error

    record = replace(
        template,
        wave_format=wave_format,
        base_key=template.base_key if base_key is None else base_key,
        sample_rate=float(audio.sample_rate),
        length=len(encoded.data),
        loop_flag=0 if loop is None else wsys.LOOPS,
        loop_start=0 if loop is None else loop[0],
        loop_end=count if loop is None else loop[1],
        sample_count=count,
        last=encoded.last,
        penult=encoded.penult,
    )
    return record, encoded.data


def _mono(audio: Audio) -> SampleArray:
    if audio.channel_count == 1:
        return audio.channels[0]

    return pcm.mix_down(audio.channels)


def _samples_in(wave_format: int, size: int) -> int:
    bits = afc_codec.WAVE_BITS.get(wave_format)
    if bits is not None:
        return size // afc_codec.frame_size(bits) * afc_codec.SAMPLES_PER_FRAME

    return size // _PCM_SIZES.get(wave_format, 1)


def _history(wave_format: int, data: memoryview, loop_start: int) -> tuple[int, int]:
    bits = afc_codec.WAVE_BITS.get(wave_format)
    if bits is None:
        return 0, 0

    return afc_codec.loop_history(data, loop_start, bits=bits)


def _template(archive: "SoundArchive", place: WavePlace) -> wsys.Wave:
    if place.records:
        return place.records[-1]

    word = _RECORD_WORDS.get(archive.family, wsys.Wave().unknown_0x28)
    return wsys.Wave(base_key=NEW_BASE_KEY, unknown_0x28=word)


def _held(wave_archive: WaveArchive) -> bytes | memoryview:
    if wave_archive.is_empty:
        where = wave_archive.external_path or "its file"
        raise EditError(f"cannot edit {describe(wave_archive)} without sample data from {where!r}")

    return Serialized().data(wave_archive)


def _placed(
    stored: bytes | memoryview, records: Sequence[wsys.Wave], index: int, data: bytes
) -> tuple[bytes, list[int]]:
    old = records[index]
    shared = any(at != index and each.offset == old.offset for at, each in enumerate(records))
    later = [each.offset for each in records if each.offset > old.offset]
    offsets = [each.offset for each in records]
    if not shared and not later:
        end = align_up(old.offset + len(data), ALIGNMENT)
        placed = bytes(stored[: old.offset]) + data
        return placed.ljust(end, b"\0"), offsets

    if not shared and old.offset + len(data) <= min(later):
        slot = min(later) - old.offset
        middle = data.ljust(slot, b"\0")
        placed = bytes(stored[: old.offset]) + middle + bytes(stored[min(later) :])
        return placed, offsets

    return _laid_out(stored, records, index, data)


def _laid_out(
    stored: bytes | memoryview, records: Sequence[wsys.Wave], index: int, data: bytes
) -> tuple[bytes, list[int]]:
    spans = sorted({(each.offset, each.length) for each in records})
    old = records[index]
    shared = any(
        at != index and (each.offset, each.length) == (old.offset, old.length) for at, each in enumerate(records)
    )
    pieces: list[bytes | memoryview] = []
    keys: list[tuple[int, int] | None] = []
    for span in spans:
        offset, length = span
        if span != (old.offset, old.length) or shared:
            pieces.append(memoryview(stored)[offset : offset + length])
            keys.append(span)

        if span == (old.offset, old.length):
            pieces.append(data)
            keys.append(None)

    starts, size = _layout([len(piece) for piece in pieces])
    placed = bytearray(size)
    for start, piece in zip(starts, pieces, strict=True):
        placed[start : start + len(piece)] = piece

    where = dict(zip(keys, starts, strict=True))
    offsets = [where[None] if at == index else where[(each.offset, each.length)] for at, each in enumerate(records)]
    return bytes(placed), offsets


def _layout(sizes: Sequence[int]) -> tuple[list[int], int]:
    starts = []
    position = 0
    for size in sizes:
        starts.append(position)
        position = align_up(position + size, ALIGNMENT)

    return starts, position


def _store(
    archive: "SoundArchive",
    place: WavePlace,
    wave_archive: WaveArchive,
    records: list[wsys.Wave],
    data: bytes | None,
    scene_ids: list[wsys.WaveId] | None = None,
    new_id: int | None = None,
) -> None:
    system = place.system
    groups = list(system.groups)
    groups[place.group] = replace(groups[place.group], waves=records)
    scenes = list(system.scenes)
    if scene_ids is not None:
        scenes[place.group] = replace(scenes[place.group], cdf=scene_ids)

    table_size = system.wave_table_size
    if new_id is not None and table_size and new_id >= table_size:
        table_size = new_id + 1

    changed = replace(system, wave_table_size=table_size, groups=groups, scenes=scenes)
    archive.replace_file_data(place.system_file, wsys.write(changed))
    if data is not None:
        archive.replace_file_data(wave_archive, data)


def _wave_ids(system: wsys.Wsys) -> list[wsys.WaveId]:
    return [
        wave_id for scene in system.scenes for wave_ids in (scene.cdf, scene.cex, scene.cst) for wave_id in wave_ids
    ]


def _check_index(place: WavePlace, wave_archive: WaveArchive, index: int) -> None:
    count = len(place.records)
    if not 0 <= index < count:
        raise NotFoundError(f"wave index {index!r} is outside {describe(wave_archive)} with {count!r} waves")

    if index >= len(place.system.scenes[place.group].cdf):
        raise EditError(f"wave {index!r} of {describe(wave_archive)} has no wave ID")
