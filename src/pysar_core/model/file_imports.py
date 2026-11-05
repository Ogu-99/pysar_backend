"""Replace archive resources with compatible encoded files.

Imports validate file kind and platform before editing. Wave references must remain valid after replacement.
Stream metadata and sequence entry points are updated with the file.
"""

from typing import Any

from pysar_core.errors import EditError, FormatError
from pysar_core.formats import FileKind
from pysar_core.formats.detection import detect
from pysar_core.formats.nw.common import INVALID_ID
from pysar_core.formats.support import format_of
from pysar_core.model import provenance, sequence_files, wave_archive_lists, wave_contents
from pysar_core.model.archive import SoundArchive
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.edit_checks import check_references_to
from pysar_core.model.families import archive_format
from pysar_core.model.files import RawWaveData, SoundFile, WaveArchive
from pysar_core.model.items import Bank, SequenceSound, Sound, StreamSound, WaveSound, describe
from pysar_core.model.stream_info import update_stream_info
from pysar_core.model.wave_archive_numbers import bank_slots, wave_archives_named_by
from pysar_core.platform import is_file_compatible
from pysar_core.sounds import nitro
from pysar_core.sounds.nw import wave_archive_index, wave_ids_in

PLAYED_KINDS: dict[type, FileKind] = {
    SequenceSound: FileKind.SEQUENCE,
    WaveSound: FileKind.WAVE_SOUND,
    StreamSound: FileKind.STREAM,
    Bank: FileKind.BANK,
}


def replace_file(
    archive: SoundArchive, item: Sound | Bank | WaveArchive, data: bytes, waves: bytes | None = None
) -> None:
    """Replace a resource with compatible file data as one undoable edit.

    Args:
        waves: Companion wave data for a Wii or JAudio bank. None retains the existing waves when the format permits it.
    """
    check_references_to(archive, item)
    if isinstance(item, WaveArchive):
        _replace_wave_archive(archive, item, data)
        return

    kind = PLAYED_KINDS.get(type(item))
    file = item.file
    if kind is None or file is None:
        raise EditError(f"cannot replace the file of {describe(item)} because it plays no file")

    contents = _read(archive, data, kind)
    if waves is not None and kind not in (FileKind.BANK, FileKind.WAVE_SOUND):
        raise EditError(f"file kind {kind.name.lower()!r} does not support companion wave data")

    with archive.history.edit(f"Replace the file of {describe(item)}"):
        if kind is FileKind.SEQUENCE:
            _replace_sequence_file(archive, file, data, contents)
        elif kind is FileKind.STREAM:
            archive.replace_file_data(file, data)
            for user in archive.users(file):
                if isinstance(user, StreamSound):
                    update_stream_info(archive, user, data)
        else:
            _replace_wave_user(archive, file, data, contents, waves)


def add_wave_archive(
    archive: SoundArchive, data: bytes, *, name: str | None = None, index: int | None = None
) -> WaveArchive:
    """Add a standalone wave archive at index or at the end and return it."""
    if not capabilities_of(archive).wave_archive_items:
        raise EditError(f"family {archive.family.display_name!r} requires wave archives owned by another file")

    _read(archive, data, FileKind.WAVE_ARCHIVE)
    wave_archive = WaveArchive(data, name=name)
    archive.add(wave_archive, index)
    return wave_archive


def _replace_wave_archive(archive: SoundArchive, wave_archive: WaveArchive, data: bytes) -> None:
    if isinstance(wave_archive, RawWaveData):
        raise EditError("replace raw wave data together with its bank or wave sound file")

    count = len(_read(archive, data, FileKind.WAVE_ARCHIVE).waves)
    needed = wave_contents.required_wave_count(archive, wave_archive)
    if count < needed:
        raise EditError(f"replacement for {describe(wave_archive)} needs {needed!r} waves, got {count!r}")

    archive.replace_file_data(wave_archive, data)


def _replace_sequence_file(archive: SoundArchive, file: SoundFile, data: bytes, contents: Any) -> None:
    sounds = [user for user in archive.users(file) if isinstance(user, SequenceSound)]
    starts = {id(sound): _start_label(sound) for sound in sounds}
    archive.replace_file_data(file, data)

    labels = [label.name for label in contents.labels]
    for sound in sounds:
        label = starts[id(sound)]
        if label not in labels:
            label = labels[0] if labels else None

        if label is not None:
            sequence_files.set_sequence_start(archive, sound, label)


def _start_label(sound: SequenceSound) -> str | None:
    try:
        return sequence_files.sequence_start(sound)
    except EditError:
        return None


def _replace_wave_user(archive: SoundArchive, file: SoundFile, data: bytes, contents: Any, waves: bytes | None) -> None:
    if waves is not None:
        if capabilities_of(archive).wave_archive_items:
            raise EditError("replace standalone wave archives separately from the files that use them")

        module = archive_format(archive.family, archive.platform)
        module.replace_with_waves(archive, file, data, waves)
    else:
        _check_waves(archive, file, contents)
        named = wave_archives_named_by(file)
        archive.replace_file_data(file, data)
        wave_archive_lists.follow(archive, file, named)

    for bank in archive.banks:
        if bank.file is file:
            provenance.forget_instruments(archive, bank)


def _check_waves(archive: SoundArchive, file: SoundFile, contents: Any) -> None:
    if capabilities_of(archive).bank_wave_archive_slots:
        _check_slot_waves(archive, file, contents)
        return

    if not capabilities_of(archive).wave_archive_items:
        wave_archive = file.wave_archive
        describes_waves = contents.waves is not None
        if describes_waves or wave_archive is None or isinstance(wave_archive, RawWaveData):
            raise EditError(f"replacement for {describe(file)} requires companion wave data")

        count = wave_contents.wave_count(archive, wave_archive)
        references = wave_contents.wave_references_in(archive, contents)
        played = max((reference.wave_index for reference in references), default=-1)
        if played >= count:
            raise EditError(f"replacement file plays wave {played!r} but its wave archive has {count!r} waves")

        return

    counts: dict[int, int] = {}
    for wave_id in wave_ids_in(contents):
        number = wave_archive_index(wave_id)
        if number is None or wave_id.wave_index == INVALID_ID:
            continue

        if number >= len(archive.wave_archives):
            raise EditError(f"replacement file names missing wave archive {number!r}")

        if number not in counts:
            counts[number] = wave_contents.wave_count(archive, archive.wave_archives[number])

        if wave_id.wave_index >= counts[number]:
            raise EditError(f"wave {wave_id.wave_index!r} exceeds archive {number!r} with {counts[number]!r} waves")


def _check_slot_waves(archive: SoundArchive, file: SoundFile, contents: Any) -> None:
    references = nitro.wave_references(contents)
    counts: dict[int, int] = {}
    for bank in archive.banks:
        if bank.file is not file:
            continue

        slots = dict(zip(bank_slots(bank), bank.wave_archives, strict=True))
        for reference in references:
            slot = reference.wave_arc_index
            wave_archive = slots.get(slot)
            if wave_archive is None:
                raise EditError(f"replacement file plays empty wave archive slot {slot!r} of {describe(bank)}")

            if id(wave_archive) not in counts:
                counts[id(wave_archive)] = wave_contents.wave_count(archive, wave_archive)

            count = counts[id(wave_archive)]
            if reference.wave_index >= count:
                raise EditError(f"wave {reference.wave_index!r} exceeds {describe(wave_archive)} with {count!r} waves")


def _read(archive: SoundArchive, data: bytes, kind: FileKind) -> Any:
    try:
        detected = detect(data)
    except FormatError as error:
        raise EditError(f"cannot identify replacement file for {kind.extension(archive.family)!r}") from error

    compatible = is_file_compatible(
        detected.family, detected.platform, target_family=archive.family, target_platform=archive.platform
    )
    if detected.kind is not kind or not compatible:
        raise EditError(f"replacement file must be {kind.extension(archive.family)!r}, got magic {detected.magic!r}")

    return format_of(detected.family, detected.platform, kind).read(data)
