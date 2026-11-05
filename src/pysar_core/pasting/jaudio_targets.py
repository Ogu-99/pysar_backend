"""Allocate JAudio resources and insert sounds into existing categories.

Category queries constrain which playback kinds a target accepts. Resource builders allocate free bank and wave-system
IDs before creating model files. Callers must group insertion operations inside a target history edit.
"""

import enum
import re
from dataclasses import dataclass
from pathlib import PurePosixPath

from pysar_core.codec.audio import Audio
from pysar_core.convert.encoding import encode_file
from pysar_core.errors import EditError, PysarCoreError, UnsupportedError
from pysar_core.formats import FileKind
from pysar_core.formats.jaudio import bst, ibnk, ibnk0, sound_table, wsys
from pysar_core.model import SoundArchive
from pysar_core.model.capabilities import JAUDIO2_TRACK_FLAGS
from pysar_core.model.files import Serialized, SoundFile, WaveArchive
from pysar_core.model.items import Bank, Player, SequenceSound, Sound, StreamSound
from pysar_core.model.jaiseq_sequences import replace_jaiseq
from pysar_core.model.jaudio1 import editing
from pysar_core.model.jaudio1 import layout as jaudio1_layout
from pysar_core.model.jaudio1 import loading as jaudio1_loading
from pysar_core.model.jaudio1.ids import category_of
from pysar_core.model.jaudio1.saving import MAX_SEQUENCE_NAME, MAX_STREAM_NAME
from pysar_core.model.jaudio2 import effects
from pysar_core.model.jaudio2 import layout as jaudio2_layout
from pysar_core.model.jaudio2 import loading as jaudio2_loading
from pysar_core.model.jaudio2.sequence_archive import new_sequence_file
from pysar_core.model.jaudio2.sounds import add_sound
from pysar_core.model.jaudio2.versions import master_volume
from pysar_core.pasting import jaudio_banks
from pysar_core.pasting.jaudio_banks import JaudioBank
from pysar_core.platform import Family
from pysar_core.sequence.commands import FULL_VOLUME
from pysar_core.sequence.jaiseq import Sequence as JaiSequence
from pysar_core.sequence.jaiseq import encode

FAMILIES = frozenset({Family.JAUDIO1, Family.JAUDIO2})


MAX_BANK_NUMBER = 0xFF
MAX_SYSTEM_ID = 0xFFFF


TABLE_FULL_VOLUME = 0xFF
MAX_VOLUME = 0xFF

STREAM_FOLDER = "Stream"

SEQUENCE_SUFFIX = ".szs"

WAVE_FILE_END = "_0.aw"


class Place(enum.Enum):
    EFFECTS = "effects"
    MUSIC = "music"
    STREAMS = "streams"


def is_jaudio(archive: SoundArchive) -> bool:
    return archive.family in FAMILIES


def place_of(archive: SoundArchive, player: Player) -> Place | None:
    """Classify an existing player's table category or return None when no category matches."""
    if archive.family is Family.JAUDIO1:
        return _jaudio1_place(archive, player)

    layout = jaudio2_layout.layout_of(archive)
    if layout is None:
        return None

    for section in layout.sections:
        for sound_set in section.sets:
            if layout.categories.get(sound_set) is not player:
                continue

            if section.effects:
                return Place.EFFECTS

            records = [layout.records.get(sound) for each in section.sets for sound in each.sounds]
            streams = any(record is not None and bst.kind_of(record) == bst.KIND_STREAM for record in records)
            return Place.STREAMS if streams else Place.MUSIC

    return None


def _jaudio1_place(archive: SoundArchive, player: Player) -> Place | None:
    layout = jaudio1_layout.layout_of(archive)
    if layout is None:
        return None

    for sound_set in archive.sound_sets:
        if not any(sound.player is player for sound in sound_set.sounds):
            continue

        category = category_of(layout, sound_set)
        if category == sound_table.SEQUENCE_CATEGORY:
            return Place.MUSIC

        if category == sound_table.STREAM_CATEGORY:
            return Place.STREAMS

        if category is not None:
            return Place.EFFECTS

    return None


def places_for(archive: SoundArchive, kind: type[Sound]) -> frozenset[Place]:
    if issubclass(kind, StreamSound):
        return frozenset({Place.STREAMS})

    if not issubclass(kind, SequenceSound):
        return frozenset()

    return frozenset({Place.MUSIC, Place.EFFECTS})


def fitting_players(archive: SoundArchive, kind: type[Sound]) -> list[Player]:
    """List existing categories that accept the requested sound kind."""
    places = places_for(archive, kind)
    return [each for each in archive.players if place_of(archive, each) in places]


def max_volume(archive: SoundArchive) -> int:
    return FULL_VOLUME if archive.family is Family.JAUDIO1 else MAX_VOLUME


def stored_volume(archive: SoundArchive, sound: Sound, volume: float) -> int:
    """Convert effective volume to the target table's stored scale and clamp it."""
    if archive.family is Family.JAUDIO1:
        return min(max(round(volume), 0), FULL_VOLUME)

    master = master_volume(archive, sound)
    stored = volume / FULL_VOLUME / master * TABLE_FULL_VOLUME
    return min(max(round(stored), 0), TABLE_FULL_VOLUME)


@dataclass(frozen=True, slots=True)
class BankNumbers:
    bank: int
    system: int


def free_numbers(archive: SoundArchive) -> BankNumbers:
    """Find unused bank and wave-system IDs.

    Unreadable existing metadata raises EditError because its IDs cannot be safely reused.
    """
    serialized = Serialized()
    banks: set[int] = set()
    for item in archive.banks:
        if item.file is not None and not item.file.is_empty:
            try:
                banks.add(ibnk.bank_number(serialized.data(item.file)))
            except PysarCoreError as err:
                raise EditError(f"cannot choose a free bank ID: bank {item.name!r} has unreadable metadata") from err

    systems = set()
    for file in archive.files:
        if file.kind is FileKind.WAVE_SYSTEM and not file.is_empty:
            try:
                systems.add(wsys.read(serialized.data(file)).wsys_id)
            except PysarCoreError as err:
                raise EditError(
                    f"cannot choose a wave-system ID: file {file.external_path!r} has unreadable metadata"
                ) from err

    bank = next((each for each in range(MAX_BANK_NUMBER + 1) if each not in banks), None)
    system = next((each for each in range(MAX_SYSTEM_ID + 1) if each not in systems), None)
    if bank is None:
        raise UnsupportedError(f"all {MAX_BANK_NUMBER + 1} bank IDs are already used")

    if system is None:
        raise UnsupportedError(f"all {MAX_SYSTEM_ID + 1} wave-system IDs are already used")

    return BankNumbers(bank, system)


def bank_version(archive: SoundArchive) -> int:
    """Choose the target bank layout from its existing bank headers."""
    serialized = Serialized()
    versions = []
    for item in archive.banks:
        if item.file is not None and not item.file.is_empty:
            try:
                versions.append(ibnk0.version_of(serialized.data(item.file)))
            except PysarCoreError as err:
                raise EditError(f"cannot choose a bank version: bank {item.name!r} has an unreadable header") from err

    return jaudio_banks.bank_version(archive.family, versions)


def wave_file_name(archive: SoundArchive, name: str) -> str:
    """Choose an unused companion wave filename from a bank display name."""
    return _free_file_name(archive, _file_stem(name), WAVE_FILE_END)


def add_bank(archive: SoundArchive, name: str, files: JaudioBank) -> Bank:
    """Insert a bank and its wave-system and external wave files."""
    first = archive.family is Family.JAUDIO1
    system = SoundFile(files.system)
    bank_file = SoundFile(files.bank)
    if first:
        # AAF pads wave systems after their declared size.
        system = SoundFile(files.system, declared=jaudio1_loading.declared(FileKind.WAVE_SYSTEM))
        kind = jaudio1_loading.declared(FileKind.WAVE_ARCHIVE)
    else:
        platform = archive.platform
        # JAudio2 also uses version-zero IBNK files. Their headers do not identify the generation.
        bank_file = SoundFile(files.bank, declared=jaudio2_loading.declared(FileKind.BANK, platform))
        kind = jaudio2_loading.declared(FileKind.WAVE_ARCHIVE, platform)

    group = wsys.read(files.system).groups[0]
    folder = wave_folder(archive)
    wave_archive = WaveArchive(
        files.waves, name=PurePosixPath(group.name).stem, external_path=f"{folder}/{group.name}", declared=kind
    )
    bank = Bank(name, bank_file, [wave_archive], wave_system=system)
    archive.add(system)
    archive.add(bank_file)
    archive.add(wave_archive)
    archive.add(bank)
    return bank


def wave_folder(archive: SoundArchive) -> str:
    for wave_archive in archive.wave_archives:
        path = wave_archive.external_path
        if path is not None and "/" in path:
            return PurePosixPath(path).parent.as_posix()

    if archive.family is Family.JAUDIO1:
        return jaudio1_layout.WAVE_FOLDER

    return jaudio2_layout.WAVE_FOLDER


def add_sequence(archive: SoundArchive, player: Player, name: str, code: JaiSequence, label: str) -> SequenceSound:
    """Insert a sequence whose entry label starts at byte zero."""
    place = place_of(archive, player)
    if place not in places_for(archive, SequenceSound):
        raise EditError(f"player {player.name!r} cannot accept a new sequence")

    data, labels = encode(code)
    if labels.get(label) != 0:
        raise EditError(f"new sequence entry {label!r} must start at byte 0, got {labels.get(label)!r}")

    if archive.family is Family.JAUDIO1 and place is Place.EFFECTS:
        effect = add_effect(archive, player)
        replace_jaiseq(archive, effect, code, label)
        return effect

    if archive.family is Family.JAUDIO1:
        named = _jaudio1_name(archive, name, MAX_SEQUENCE_NAME)
        return editing.add_sequence_sound(archive, named, data)

    sound: SequenceSound
    if place is Place.EFFECTS:
        collection = _collection(archive)
        sound = SequenceSound(name=name, file=collection, player=player, start_offset=0)
        add_sound(archive, sound)
        effects.set_effect_code(archive, sound, code, label)
        return sound

    file_name = _free_file_name(archive, _file_stem(name).lower(), SEQUENCE_SUFFIX)
    file = new_sequence_file(archive, data, file_name)
    archive.add(file)
    sound = SequenceSound(name=name, file=file, player=player)
    add_sound(archive, sound)
    return sound


def add_effect(archive: SoundArchive, player: Player) -> SequenceSound:
    """Allocate an entry in an existing JAudio1 effects category."""
    category = effect_category(archive, player)
    if category is None:
        raise EditError(f"player {player.name!r} is not a sound-effect category")

    return editing.add_sound_effect(archive, category)


def effect_category(archive: SoundArchive, player: Player) -> int | None:
    layout = jaudio1_layout.layout_of(archive)
    if layout is None or _jaudio1_place(archive, player) is not Place.EFFECTS:
        return None

    for sound_set in archive.sound_sets:
        if any(sound.player is player for sound in sound_set.sounds):
            return category_of(layout, sound_set)

    return None


def add_stream(
    archive: SoundArchive, player: Player, name: str, audio: Audio, *, sample_format: int | None = None
) -> StreamSound:
    """Encode and insert a stream in an existing stream category."""
    if place_of(archive, player) is not Place.STREAMS:
        raise EditError(f"player {player.name!r} cannot accept a stream")

    if archive.family is Family.JAUDIO1:
        named = _jaudio1_name(archive, name, MAX_STREAM_NAME - len(".afc"))
        return editing.add_stream_sound(archive, named, audio, loop=audio.loop is not None)

    data = encode_file(audio, FileKind.STREAM, archive.target, sample_format=sample_format)
    extension = FileKind.STREAM.extension(archive.family)
    file_name = _free_file_name(archive, _file_stem(name).lower(), extension)
    path = f"{_stream_folder(archive)}/{file_name}"
    file = SoundFile(data, external_path=path)
    archive.add(file)
    sound = StreamSound(
        name=name, file=file, player=player, channel_count=0, track_flags=JAUDIO2_TRACK_FLAGS, fx_sends=[]
    )
    add_sound(archive, sound)
    return sound


def _collection(archive: SoundArchive) -> SoundFile:
    for file in archive.files:
        if file.kind is FileKind.SEQUENCE_COLLECTION:
            return file

    raise EditError("cannot add a sound effect: the archive has no SE collection")


def _stream_folder(archive: SoundArchive) -> str:
    for sound in archive.sounds:
        file = sound.file if isinstance(sound, StreamSound) else None
        path = None if file is None else file.external_path
        if path is not None and "/" in path:
            return PurePosixPath(path).parent.as_posix()

    return STREAM_FOLDER


def _jaudio1_name(archive: SoundArchive, name: str, longest: int) -> str:
    plain = _file_stem(name).encode("ascii", "replace").decode("ascii").replace("?", "_")
    candidate = plain[:longest]
    taken = {(sound.name or "").casefold() for sound in archive.sounds}
    number = 2
    while candidate.casefold() in taken:
        suffix = f"_{number}"
        candidate = plain[: longest - len(suffix)] + suffix
        number += 1

    return candidate


def _file_stem(name: str) -> str:
    stem = re.sub(r"[/\\\x00-\x1f]", "_", name) or "sound"
    return stem.replace(".", "_") if stem in {".", ".."} else stem


def _free_file_name(archive: SoundArchive, stem: str, suffix: str) -> str:
    taken = {PurePosixPath(file.external_path).name.casefold() for file in archive.files if file.external_path}
    candidate = f"{stem}{suffix}"
    number = 2
    while candidate.casefold() in taken:
        candidate = f"{stem}_{number}{suffix}"
        number += 1

    return candidate
