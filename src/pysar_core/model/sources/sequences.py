"""Decode the sequence code played by archive sounds.

code_of() returns shared read-only code and its entry command. placed_code_of() also returns command positions.
JAudio1 effects can expose their own entry within a shared engine through own_code_of().

Concurrent requests share raw-file decoding. Parsed files bypass the cache because their contents can change in place.
Large JAudio collections benefit from retaining a bounded set of decoded sequences.
"""

import threading
from typing import TYPE_CHECKING, Any, NamedTuple
from weakref import WeakKeyDictionary

from pysar_core.errors import RenderError, UnsupportedError
from pysar_core.formats import FileKind
from pysar_core.model.families import decoded_code, se_code
from pysar_core.model.files import StoredFile
from pysar_core.model.items import SequenceSound, describe
from pysar_core.platform import Family
from pysar_core.sequence.bytecode import Sequence
from pysar_core.sequence.commands import Command, Data
from pysar_core.sequence.jaiseq.bytecode import Sequence as JaiSequence
from pysar_core.sequence.jaiseq.bytecode import kept_layout
from pysar_core.sequence.languages import AnySequence, language_for, language_of

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

from ._cache import _put, _take
from .files import _contents

_Places = dict[Command | Data, int]
_AnyPlaces = dict[Any, int]


class _DecodedSequence(NamedTuple):
    file: StoredFile
    snapshot: object
    sequence: AnySequence
    commands: dict[int, Any]
    positions: _AnyPlaces
    history_state: object


_sequences: "WeakKeyDictionary[SoundArchive, dict[int, _DecodedSequence]]" = WeakKeyDictionary()
CACHED_SEQUENCES = 16
_decoding: dict[tuple[int, int], threading.Event] = {}
_decoding_lock = threading.Lock()
_SEQUENCE_KINDS = {FileKind.SEQUENCE, FileKind.SEQUENCE_ARCHIVE, FileKind.SEQUENCE_COLLECTION}


def sequence_of(archive: "SoundArchive", sound: SequenceSound) -> tuple[Sequence, Command]:
    """Return SEQ code and its entry command.

    Raises:
        UnsupportedError: If the archive uses another sequence language.
    """
    sequence, start, _ = placed_sequence_of(archive, sound)
    return sequence, start


def placed_sequence_of(archive: "SoundArchive", sound: SequenceSound) -> tuple[Sequence, Command, _Places]:
    """Return shared read-only SEQ code with its entry command and item positions.

    Positions are indices in the command list. They are not byte offsets.
    """
    sequence, start, places = _placed_code(archive, sound)
    if not isinstance(sequence, Sequence):
        language = language_for(sequence).name
        family = archive.family.display_name
        raise UnsupportedError(f"cannot read {family!r} sequences as SEQ: their language is {language!r}")

    return sequence, start, places


def placed_code_of(archive: "SoundArchive", sound: SequenceSound) -> tuple[AnySequence, Command, _AnyPlaces]:
    """Return shared read-only code with its entry command and item positions for any sequence language."""
    return _placed_code(archive, sound)


def code_of(archive: "SoundArchive", sound: SequenceSound) -> tuple[AnySequence, Command]:
    """Return shared read-only sequence code and the command at the sound's start offset."""
    sequence, start, _ = _placed_code(archive, sound)
    return sequence, start


def own_code_of(archive: "SoundArchive", sound: SequenceSound) -> tuple[AnySequence, Command, bool]:
    """Resolve an effect's own entry inside a shared engine.

    Returns:
        Sequence and entry command followed by whether the entry runs through a JAudio1 SE engine.
    """
    found = se_code(archive, sound)
    if found is not None:
        return (*found, True)

    return (*code_of(archive, sound), False)


def _placed_code(archive: "SoundArchive", sound: SequenceSound) -> tuple[AnySequence, Command, _AnyPlaces]:
    sequence, commands, places = _decoded_sequence(archive, sound)
    start = commands.get(sound.start_offset)
    if not isinstance(start, Command):
        offset = sound.start_offset
        raise RenderError(f"cannot play {describe(sound)}: no command starts at offset {offset!r}")

    return sequence, start, places


def _decoded_sequence(archive: "SoundArchive", sound: SequenceSound) -> tuple[AnySequence, dict[int, Any], _AnyPlaces]:
    file = sound.file
    decoded = _sequences.setdefault(archive, {})
    while True:
        cached = _take(decoded, id(file))
        if file is not None and cached is not None and _still_decoded(archive, file, cached):
            _, _, sequence, commands, places, _ = cached
            return sequence, commands, places

        if file is None or file.is_loaded:
            return _decode_sequence(archive, sound)

        key = (id(archive), id(file))
        with _decoding_lock:
            other = _decoding.get(key)
            if other is None:
                mine = _decoding[key] = threading.Event()
                break

        other.wait()

    try:
        return _decode_sequence(archive, sound)
    finally:
        with _decoding_lock:
            del _decoding[key]

        mine.set()


def _still_decoded(archive: "SoundArchive", file: StoredFile, cached: _DecodedSequence) -> bool:
    cached_file, snapshot, *_ = cached
    # JAudio1 decoding uses category sizes from the editable sound table.
    if archive.family is Family.JAUDIO1 and (
        archive.history.editing or cached.history_state is not archive.history.state
    ):
        return False
    return cached_file is file and snapshot is file.snapshot() and not file.is_loaded


def _decode_sequence(archive: "SoundArchive", sound: SequenceSound) -> tuple[AnySequence, dict[int, Any], _AnyPlaces]:
    file = sound.file
    decoded = _sequences.setdefault(archive, {})
    contents, formats = _contents(archive, file, _SEQUENCE_KINDS, sound)
    own = decoded_code(archive, sound)
    if own is not None:
        sequence, offsets = own
    else:
        sequence = formats.sequence_of(contents)
        offsets = _command_offsets(archive, sequence)

    commands = dict(zip(offsets, sequence.commands, strict=True))
    places = sequence.positions()
    cacheable = archive.family is not Family.JAUDIO1 or not archive.history.editing
    if file is not None and not file.is_loaded and cacheable:
        kept = _DecodedSequence(file, file.snapshot(), sequence, commands, places, archive.history.state)
        _put(decoded, id(file), kept, CACHED_SEQUENCES)

    return sequence, commands, places


def _command_offsets(archive: "SoundArchive", sequence: AnySequence) -> list[int]:
    if isinstance(sequence, JaiSequence):
        return kept_layout(sequence)[2]

    return language_of(archive.family).command_offsets(sequence)
