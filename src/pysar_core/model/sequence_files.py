"""Edit sequence files and the entry points used by their sounds.

replace_sequence() accepts decoded code. play_sequence_file() accepts a complete file. Shared files are copied before
replacement so other sounds keep their code. Groups that load the original also load the replacement.

NintendoWare labels may begin with an allocation command. The sound normally starts after it and stores its track mask.
Versions without stored masks execute that command instead. Standalone Nitro sequences always start at byte zero.

Nitro sequence-archive entries retain their shared file. Replacement code either supplies every existing entry label or
is appended after the original code. JAudio edits are delegated to jaiseq_sequences.
"""

import weakref
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache, partial
from typing import TYPE_CHECKING

from pysar_core.binary import Buffer
from pysar_core.errors import EditError, FormatError, MmlError, PysarCoreError, UnsupportedError
from pysar_core.formats import FileKind
from pysar_core.formats.detection import detect
from pysar_core.formats.nitro.ssar import Ssar
from pysar_core.formats.nitro.sseq import Sseq
from pysar_core.formats.nw.seq import Sequence as CtrSequenceFile
from pysar_core.formats.nw4r.rseq import Rseq
from pysar_core.formats.support import format_of
from pysar_core.model import sources
from pysar_core.model.families import language_of_archive, stores
from pysar_core.model.files import SoundFile
from pysar_core.model.items import Group, SequenceSound, SoundSet, describe
from pysar_core.model.limits import make_room
from pysar_core.model.nitro.sequences import rebuilt_archive, sequence_archive_of
from pysar_core.model.nitro.tables import archive_index, archive_indexes
from pysar_core.sequence import bytecode
from pysar_core.sequence.bytecode import Sequence, alloctrack_at
from pysar_core.sequence.commands import FIRST_TRACK
from pysar_core.sequence.dialect import CTR, NITRO, WII, Dialect
from pysar_core.sequence.jaiseq.bytecode import Sequence as JaiSequence
from pysar_core.sequence.languages import AnySequence, SeqLanguage, language_of
from pysar_core.sounds import nitro, sound_formats

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


JAISEQ_START = "start"


SequenceFile = Rseq | CtrSequenceFile | Sseq | Ssar

Start = tuple[int, int]


OwnLabel = Callable[[], str | None]


def sequence_start(sound: SequenceSound, archive: "SoundArchive | None" = None) -> str | None:
    """Find the label matching a sound's entry point.

    Args:
        archive: Enables JAudio decoding and gives a Nitro entry's own label priority over aliases.

    Returns:
        None when no label matches the stored entry point.
    """
    if archive is not None and not isinstance(language_of(archive.family), SeqLanguage):
        sequence, start = sources.code_of(archive, sound)
        found = (name for name, command in sequence.labels.items() if command is start)
        return next(found, None)

    def own() -> str | None:
        index = None if archive is None else archive_index(archive, sound)
        return None if index is None else nitro.ARCHIVE_LABEL.format(index)

    return _sequence_start(sound, own)


def _sequence_start(sound: SequenceSound, own: OwnLabel) -> str | None:
    if sound.file is None:
        raise EditError(f"cannot select an entry for {describe(sound)} without a sequence file")

    read = _read_sequence(sound.file)
    return read.label_at((sound.start_offset, sound.track_flags), own)


def set_sequence_start(archive: "SoundArchive", sound: SequenceSound, label: str) -> None:
    """Set the entry offset and allocated tracks for a label in the sound's file."""
    if sound.file is None:
        raise EditError(f"cannot select an entry for {describe(sound)} without a sequence file")

    start_offset, track_flags = label_start(archive, sound.file, label)
    archive.set(sound, start_offset=start_offset, track_flags=track_flags)


def labels_of(file: SoundFile) -> list[str]:
    """Return sequence labels in file order. Parsed file edits are read on each call."""
    return list(_read_sequence(file).labels)


def label_start(archive: "SoundArchive", file: SoundFile, label: str) -> tuple[int, int]:
    """Resolve a label to its byte offset and track-allocation mask.

    Formats with stored track masks skip an initial allocation command. Other formats execute it.
    """
    read = _read_sequence(file)
    offsets = read.labels
    if label not in offsets:
        raise EditError(f"sequence has no label {label!r}")

    on_alloctrack = not stores(archive, SequenceSound, "track_flags")
    return _start_at(read.contents, offsets[label], on_alloctrack=on_alloctrack)


@dataclass(frozen=True, slots=True)
class _LabelStarts:
    at: dict[Start, list[str]]

    unreadable: list[str]

    order: dict[str, int]

    @classmethod
    def of(cls, sequence: SequenceFile, labels: dict[str, int]) -> "_LabelStarts":
        code, dialect = sequence.sequence_data, _dialect(sequence)
        at: dict[Start, list[str]] = {}
        unreadable: list[str] = []
        for name, offset in labels.items():
            try:
                after, on = _code_starts(code, offset, dialect)
            except PysarCoreError:
                unreadable.append(name)
                continue

            at.setdefault(after, []).append(name)
            if on != after:
                at.setdefault(on, []).append(name)

        order = {name: place for place, name in enumerate(labels)}
        return cls(at, unreadable, order)

    def candidates(self, start: Start) -> list[str]:
        # An unreadable earlier label must still raise before a later matching label can be selected.
        found = self.at.get(start, [])
        if not self.unreadable:
            return found

        return sorted({*found, *self.unreadable}, key=self.order.__getitem__)


class _ReadSequence:
    __slots__ = ("_starts", "contents", "kept", "labels")

    def __init__(self, contents: SequenceFile, *, kept: bool) -> None:
        self.contents = contents

        self.labels = _labels(contents)

        self.kept = kept
        self._starts: _LabelStarts | None = None

    def label_at(self, start: Start, own: OwnLabel) -> str | None:
        if not self.kept:
            return self._label_in_order(start, own())

        if self._starts is None:
            self._starts = _LabelStarts.of(self.contents, self.labels)

        candidates = self._starts.candidates(start)
        if not candidates:
            return None

        first = candidates[0]
        if len(candidates) > 1:
            name = own()
            if name in candidates:
                first = name

        if first in self._starts.unreadable:
            self._code_starts(first)

        return first

    def _label_in_order(self, start: Start, own: str | None) -> str | None:
        labels = self.labels
        if own in labels:
            labels = {own: labels[own], **labels}

        for name in labels:
            if start in self._code_starts(name):
                return name

        return None

    def _code_starts(self, label: str) -> tuple[Start, Start]:
        sequence = self.contents
        offset = self.labels[label]
        return _code_starts(sequence.sequence_data, offset, _dialect(sequence))


_read = weakref.WeakKeyDictionary[object, _ReadSequence]()
KEPT_SEQUENCES = 16


def _read_sequence(file: SoundFile) -> _ReadSequence:

    snapshot = None if file.is_external or file.is_loaded else file.snapshot()
    if snapshot is None:
        return _ReadSequence(_sequence_file(file), kept=False)

    read = _read.pop(snapshot, None)
    if read is None:
        read = _ReadSequence(_sequence_file(file), kept=True)

    _read[snapshot] = read
    if len(_read) > KEPT_SEQUENCES:
        del _read[next(iter(_read))]

    return read


def _sequence_file(file: SoundFile) -> SequenceFile:
    contents = None if file.is_external else file.peek_contents()
    if not isinstance(contents, SequenceFile):
        raise EditError("cannot read sequence entries from a file of another kind")

    return contents


def _labels(sequence: SequenceFile) -> dict[str, int]:
    if isinstance(sequence, Sseq | Ssar):
        return nitro.sequence_labels(sequence)

    return {label.name: label.offset for label in sequence.labels}


def _dialect(sequence: SequenceFile) -> Dialect:
    if isinstance(sequence, Sseq | Ssar):
        return NITRO

    return CTR if isinstance(sequence, CtrSequenceFile) else WII


def _start_at(sequence: SequenceFile, offset: int, *, on_alloctrack: bool = False) -> tuple[int, int]:
    return _code_start_at(sequence.sequence_data, offset, _dialect(sequence), on_alloctrack)


def _code_start_at(code: Buffer, offset: int, dialect: Dialect, on_alloctrack: bool = False) -> tuple[int, int]:
    after, on = _code_starts(code, offset, dialect)
    return on if on_alloctrack else after


def _code_starts(code: Buffer, offset: int, dialect: Dialect) -> tuple[Start, Start]:
    found = alloctrack_at(code, offset, dialect)
    if found is None:
        return (offset, FIRST_TRACK), (offset, FIRST_TRACK)

    command, end = found
    return (end, command.tracks | FIRST_TRACK), (offset, command.tracks)


def mml_sequence(archive: "SoundArchive", text: str) -> AnySequence:
    """Parse MML using the archive's sequence dialect.

    Raises:
        MmlError: Includes all reported text mistakes.
    """
    sequence: AnySequence = language_of_archive(archive).from_mml(text)
    return sequence


def mml_mistakes(archive: "SoundArchive", text: str) -> list[tuple[int, str]]:
    """Return MML diagnostics as line-number and message pairs."""
    try:
        mml_sequence(archive, text)
    except MmlError as error:
        return error.mistakes

    return []


def replace_sequence(
    archive: "SoundArchive", sound: SequenceSound, sequence: AnySequence, label: str | None = None
) -> None:
    """Replace one sound's code in an undoable edit.

    Args:
        label: Entry label. None selects the first label in the sequence.
    """
    _check_dialect(archive, sequence)
    if isinstance(sequence, JaiSequence):
        _replace_jaiseq(archive, sound, sequence, label)
        return

    label = _start_label(sequence, label)
    sound_set = sequence_archive_of(archive, sound)
    if sound_set is not None:
        _replace_archived(archive, sound, sound_set, sequence, label)
        return

    data, label = sequence_file_data(archive, sequence, label)
    play_sequence_file(archive, sound, data, label)


def play_sequence_file(archive: "SoundArchive", sound: SequenceSound, data: bytes, label: str | None = None) -> None:
    """Replace one sound's code from a complete sequence file.

    Shared NintendoWare files are copied. Nitro sequence-archive entries retain their shared container.
    JAudio inputs are raw BMS code.

    Args:
        label: Entry label. None selects the file's first label.
    """
    language = language_of_archive(archive)
    if not isinstance(language, SeqLanguage):
        start = label or JAISEQ_START
        _replace_jaiseq(archive, sound, language.decode(data, {start: 0}), start)
        return

    sound_set = sequence_archive_of(archive, sound)
    if sound_set is not None:
        sequence = _file_sequence(archive, data)
        label = _start_label(sequence, label)
        _replace_archived(archive, sound, sound_set, sequence, label)
        return

    label = _file_label(archive, data, label)
    with archive.history.edit(f"Replace the sequence of {describe(sound)}"):
        file = sound.file
        if file is not None and _plays_alone(archive, file, sound):
            archive.replace_file_data(file, data)
        else:
            new_file = SoundFile(data)
            archive.add(new_file)
            if file is not None:
                for group in archive.groups_of(file):
                    archive.add_to_group(group, new_file)

            archive.set(sound, file=new_file)

        set_sequence_start(archive, sound, label)


def _replace_jaiseq(archive: "SoundArchive", sound: SequenceSound, sequence: JaiSequence, label: str | None) -> None:

    from pysar_core.model.jaiseq_sequences import replace_jaiseq

    if label is None:
        label = next(iter(sequence.labels), None)
        if label is None:
            raise EditError("sequence has no entry label")

    replace_jaiseq(archive, sound, sequence, label)


def add_sequence_sound(
    archive: "SoundArchive",
    sound: SequenceSound,
    sequence: AnySequence,
    label: str | None = None,
    index: int | None = None,
) -> None:
    """Add a prepared sound with a newly encoded sequence file.

    The sound must already refer to its intended player and banks. It must not have a file.

    Args:
        label: Entry label. None selects the sequence's first label.
        index: Position in the archive sound list. None appends.
    """
    if not isinstance(sequence, Sequence):
        raise UnsupportedError("cannot add JaiSeq sounds here. Use the JAudio sound-table editing functions")

    label = _start_label(sequence, label)
    data, label = sequence_file_data(archive, sequence, label)
    add_sequence_sound_file(archive, sound, data, label, index)


def add_sequence_sound_file(
    archive: "SoundArchive", sound: SequenceSound, data: bytes, label: str | None = None, index: int | None = None
) -> None:
    """Add a prepared sound with a complete sequence file.

    The sound must have no file. The input must match the archive's platform and family.

    Args:
        label: Entry label. None selects the file's first label.
        index: Position in the archive sound list. None appends.
    """
    if sound.file is not None:
        raise EditError(f"cannot create a file for {describe(sound)}: it already has one. Use SoundArchive.add()")

    label = _file_label(archive, data, label)
    with archive.history.edit(f"Add {describe(sound)}"):
        file = SoundFile(data)
        archive.add(file)
        archive.history.set(sound, "file", file)
        archive.add(sound, index)
        set_sequence_start(archive, sound, label)
        make_room(archive, sound)


def _file_label(archive: "SoundArchive", data: bytes, label: str | None) -> str:
    contents = _read_sequence_file(archive, data, {FileKind.SEQUENCE})
    names = list(_labels(contents))
    if label is None:
        if not names:
            raise EditError("sequence has no entry label")

        return names[0]

    if label not in names:
        raise EditError(f"sequence has no label {label!r}")

    return label


def _read_sequence_file(archive: "SoundArchive", data: bytes, kinds: set[FileKind]) -> SequenceFile:
    platform = archive.platform
    try:
        detected = detect(data)
    except FormatError as error:
        raise EditError(f"cannot read a {platform.value!r} sequence file with signature {data[:4]!r}") from error

    same = detected.family is archive.family and detected.platform is platform
    if detected.kind not in kinds or not same:
        raise EditError(f"expected a {platform.value!r} sequence file, got {detected.magic!r}")

    contents = format_of(archive.family, platform, detected.kind).read(data)
    if not isinstance(contents, SequenceFile):
        raise EditError(f"expected a {platform.value!r} sequence file, got {detected.magic!r}")

    return contents


def _file_sequence(archive: "SoundArchive", data: bytes) -> Sequence:
    kinds = {FileKind.SEQUENCE, FileKind.SEQUENCE_ARCHIVE}
    contents = _read_sequence_file(archive, data, kinds)
    sequence = sound_formats(archive.family, archive.platform).sequence_of(contents)
    if not isinstance(sequence, Sequence):
        family = archive.family.display_name
        raise EditError(f"cannot edit sequence files from unsupported family {family!r}")

    return sequence


def _start_label(sequence: Sequence, label: str | None) -> str:
    if label is None:
        if not sequence.labels:
            raise EditError("sequence has no entry label")

        return next(iter(sequence.labels))

    if label not in sequence.labels:
        raise EditError(f"sequence has no label {label!r}")

    return label


def sequence_file_data(archive: "SoundArchive", sequence: AnySequence, label: str) -> tuple[bytes, str]:
    """Encode a sequence for the archive and return its stored entry label.

    Nitro files omit labels and require the requested entry to be at byte zero.
    """
    _check_dialect(archive, sequence)
    if not isinstance(sequence, Sequence):
        raise UnsupportedError(
            "cannot encode a standalone JaiSeq file here. Use the JAudio sound-table editing functions"
        )

    _start_label(sequence, label)

    formats = sound_formats(archive.family, archive.platform)
    data = formats.write_sequence(sequence, archive.target)
    written = _read_sequence_file(archive, data, {FileKind.SEQUENCE})
    labels = _labels(written)
    if label in labels:
        return data, label

    _, offsets = bytecode.encode(sequence)
    at_start = [name for name, offset in labels.items() if offset == 0]
    if offsets[label] == 0 and at_start:
        return data, at_start[0]

    platform = archive.platform.value
    raise EditError(f"cannot start a {platform!r} sequence at label {label!r}: its offset must be zero")


def _check_dialect(archive: "SoundArchive", sequence: AnySequence) -> None:
    if not language_of_archive(archive).takes(sequence):
        raise EditError(f"cannot play dialect {sequence.dialect.name!r} in a {archive.platform.value!r} archive")


def _plays_alone(archive: "SoundArchive", file: SoundFile, sound: SequenceSound) -> bool:
    if file.is_external:
        return False

    users = [user for user in archive.users(file) if not isinstance(user, Group)]
    return users == [sound]


def _replace_archived(
    archive: "SoundArchive", sound: SequenceSound, sound_set: SoundSet, sequence: Sequence, label: str
) -> None:
    _check_dialect(archive, sequence)
    file = sound.file
    try:
        read = None if file is None else _read_sequence(file)
    except EditError:
        read = None

    contents = None if read is None else read.contents
    if file is None or not isinstance(contents, Ssar):
        raise EditError(
            f"cannot replace an archived sequence for {describe(sound)}: its file is not a sequence archive"
        )

    others = [each for each in sound_set.sounds if isinstance(each, SequenceSound) and each is not sound]

    indexes = cache(partial(archive_indexes, archive))
    labels = [_sequence_start(each, partial(_own_label, indexes, each)) for each in others]
    starts: dict[int, tuple[SequenceSound, int]] = {}
    if all(each is not None and each in sequence.labels for each in labels):
        code, offsets = bytecode.encode(sequence)
        for each, name in zip(others, labels, strict=True):
            if name is not None:
                starts[id(each)] = (each, offsets[name])

        starts[id(sound)] = (sound, offsets[label])
    else:
        code, start = _appended(contents, sequence, label, sound_set)
        starts[id(sound)] = (sound, start)

    with archive.history.edit(f"Replace the sequence of {describe(sound)}"):
        for each, offset in starts.values():
            start_offset, track_flags = _code_start_at(code, offset, NITRO)
            archive.set(each, start_offset=start_offset, track_flags=track_flags)

        data = rebuilt_archive(archive, sound_set, code, contents.version)
        archive.replace_file_data(file, data)


def _own_label(indexes: Callable[[], dict[int, int]], sound: SequenceSound) -> str | None:
    index = indexes().get(id(sound))
    return None if index is None else nitro.ARCHIVE_LABEL.format(index)


def _appended(contents: Ssar, sequence: Sequence, label: str, sound_set: SoundSet) -> tuple[bytes, int]:
    old_code = contents.sequence_data
    starts = {sound.start_offset for sound in sound_set.sounds if isinstance(sound, SequenceSound)}
    starts |= set(nitro.sequence_labels(contents).values())
    labels = {f"start_{offset}": offset for offset in sorted(starts)}
    old = bytecode.decode(old_code, labels, NITRO)

    laid_out, _ = bytecode.encode(old)
    padding = old_code[len(laid_out) :]
    if bytes(old_code[: len(laid_out)]) != laid_out or any(padding):
        raise EditError("cannot append code because the original sequence archive does not encode unchanged")

    combined = Sequence([*old.commands, *sequence.commands], {}, NITRO)
    code, _ = bytecode.encode(combined)

    offsets = bytecode.command_offsets(combined)
    position = len(old.commands) + sequence.commands.index(sequence.labels[label])
    return code, offsets[position]
