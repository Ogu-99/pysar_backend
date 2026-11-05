"""Translate sequence track allocation between Wii archive versions.

Beta archives read an alloctrack command at the sequence entry. Later versions store track flags in RSAR metadata.
Retargeting adjusts entry offsets through history while leaving the shared sequence code unchanged.
"""

from pysar_core.errors import PysarCoreError
from pysar_core.formats.nw4r import rsar
from pysar_core.formats.nw4r.rseq import Rseq
from pysar_core.model.files import SoundFile
from pysar_core.model.history import History
from pysar_core.model.items import SequenceSound
from pysar_core.sequence.bytecode import alloctrack_at
from pysar_core.sequence.commands import FIRST_TRACK
from pysar_core.versions import Version


def starts_on_alloctrack(version: Version) -> bool:
    """Whether this archive version obtains reserved tracks from an entry command."""
    return not rsar.TRACK_ALLOCATION.available_in(version)


def _sequence_of(sound: SequenceSound) -> Rseq | None:
    file = sound.file
    if not isinstance(file, SoundFile) or file.is_external:
        return None

    try:
        sequence = file.peek_contents()
    except PysarCoreError:
        return None

    return sequence if isinstance(sequence, Rseq) else None


def tracks_from_sequence(sound: SequenceSound) -> int | None:
    """Read the entry track mask without retaining parsed contents. Return None for unreadable data."""
    sequence = _sequence_of(sound)
    if sequence is None:
        return None

    try:
        found = alloctrack_at(sequence.sequence_data, sound.start_offset)
    except PysarCoreError:
        return None

    return FIRST_TRACK if found is None else found[0].tracks


def reserves_other_tracks(sound: SequenceSound) -> bool:
    tracks = tracks_from_sequence(sound)
    return tracks is not None and sound.track_flags != tracks


def start_after_alloctrack(history: History, sound: SequenceSound) -> None:
    """Move past an entry allocation command and store its tracks through history.

    Unreadable sequence data leaves the sound unchanged.
    """
    sequence = _sequence_of(sound)
    if sequence is None:
        return

    try:
        found = alloctrack_at(sequence.sequence_data, sound.start_offset)
    except PysarCoreError:
        return

    tracks = FIRST_TRACK
    if found is not None:
        command, end = found
        history.set(sound, "start_offset", end)
        tracks = command.tracks | FIRST_TRACK

    history.set(sound, "track_flags", tracks)


def start_on_alloctrack(history: History, sound: SequenceSound) -> None:
    """Move back to a labeled allocation command ending at the current entry offset."""
    sequence = _sequence_of(sound)
    if sequence is None:
        return

    for label in sequence.labels:
        try:
            found = alloctrack_at(sequence.sequence_data, label.offset)
        except PysarCoreError:
            continue

        if found is not None and found[1] == sound.start_offset:
            history.set(sound, "start_offset", label.offset)
            return
