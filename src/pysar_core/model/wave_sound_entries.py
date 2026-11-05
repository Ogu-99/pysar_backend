"""Read and edit the settings used when a wave sound plays.

Settings live in different records across format families. Older Wii files omit some settings and play fixed defaults.
Edits update group copies together and enable the required options in newer formats.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from pysar_core.errors import EditError
from pysar_core.formats.nw import wsd
from pysar_core.formats.nw.wsd import NoteInfoOption, WaveSoundInfoOption
from pysar_core.formats.nw4r import rwsd
from pysar_core.model.archive import SoundArchive
from pysar_core.model.edit_checks import check_references_to
from pysar_core.model.files import SoundFile
from pysar_core.model.wave_contents import wave_sound_entries_in

SETTINGS = ("pitch", "pan", "surround_pan", "volume", "original_key", "attack", "decay", "sustain", "hold", "release")
ENVELOPE = ("attack", "decay", "sustain", "hold", "release")
WII_INFO = ("pitch", "pan", "surround_pan")


@dataclass(frozen=True, slots=True)
class _Place:
    in_note: bool
    option: WaveSoundInfoOption | NoteInfoOption


_NEWER_PLACES: dict[str, _Place] = {
    "pitch": _Place(False, WaveSoundInfoOption.PITCH),
    "pan": _Place(False, WaveSoundInfoOption.PAN),
    "surround_pan": _Place(False, WaveSoundInfoOption.PAN),
    "volume": _Place(True, NoteInfoOption.VOLUME),
    "original_key": _Place(True, NoteInfoOption.KEY),
    **{name: _Place(False, WaveSoundInfoOption.ENVELOPE) for name in ENVELOPE},
}


def stored_settings(file: SoundFile) -> tuple[str, ...]:
    """Return editable setting names supported by this file version."""
    return _stored(file.peek_contents())


def entry_settings(file: SoundFile, index: int) -> dict[str, Any]:
    """Return playback values for an entry. Unsupported fields use the format defaults."""
    contents = file.peek_contents()
    entry = _entry(file, contents, index)
    return _played(entry, _stored(contents))


def set_entry(archive: SoundArchive, file: SoundFile, index: int, **values: Any) -> None:
    """Edit entry settings and matching group copies in one history edit.

    Raises:
        EditError: If a setting is unknown or changes a value that the file version cannot store.
    """
    check_references_to(archive, file)
    unknown = set(values) - set(SETTINGS)
    if unknown:
        raise EditError(f"unknown wave sound entry settings {sorted(unknown)!r}")

    files = [file, *archive.group_copies(file)]
    with archive.history.edit("Change wave sound entry"):
        for stored in files:
            contents = stored.contents
            entry = _entry(stored, contents, index)
            kept = _stored(contents)
            _check_stored(contents, _played(entry, kept), kept, values)
            for name, target in _targets(entry):
                if name in values and name in kept:
                    archive.history.set(target, name, values[name])
                    _add_option(archive, entry, name)


def _entry(file: SoundFile, contents: object, index: int) -> Any:
    entries = wave_sound_entries_in(file, contents)
    if not 0 <= index < len(entries):
        raise EditError(f"wave sound entry index {index!r} is outside the {len(entries)!r} stored entries")

    return entries[index]


def _stored(contents: object) -> tuple[str, ...]:
    if not isinstance(contents, rwsd.Rwsd):
        return SETTINGS

    version = contents.version
    if not rwsd.ENTRY_DETAILS.available_in(version):
        return ()

    if not rwsd.NOTE_PARAMS.available_in(version):
        return tuple(name for name in SETTINGS if name not in WII_INFO)

    return SETTINGS


def _played(entry: Any, stored: tuple[str, ...]) -> dict[str, Any]:
    played = {name: getattr(target, name) for name, target in _targets(entry)}
    if len(stored) < len(SETTINGS):
        defaults = dict(_targets(rwsd.single_note_wsd(0)))
        for name in SETTINGS:
            if name not in stored:
                played[name] = getattr(defaults[name], name)

    return played


def _check_stored(contents: Any, current: dict[str, Any], stored: tuple[str, ...], values: dict[str, Any]) -> None:
    changed = [name for name in values if name not in stored and values[name] != current[name]]
    if not changed:
        return

    version = contents.version
    raise EditError(f"wave sound data version {str(version)!r} cannot store entry settings {changed!r}")


def _targets(entry: Any) -> Iterator[tuple[str, Any]]:
    if not entry.notes:
        raise EditError("cannot read settings from a wave sound entry with no notes")

    note = entry.notes[0]
    for name in SETTINGS:
        if isinstance(entry, wsd.WaveSound):
            if _NEWER_PLACES[name].in_note:
                yield name, note
            else:
                info = entry.info
                yield name, info.adshr_curve if name in ENVELOPE else info
        else:
            yield name, entry.info if name in WII_INFO else note


def _add_option(archive: SoundArchive, entry: Any, name: str) -> None:
    if not isinstance(entry, wsd.WaveSound):
        return

    place = _NEWER_PLACES[name]
    holder = entry.notes[0] if place.in_note else entry.info
    if place.option not in holder.options:
        archive.history.set(holder, "options", holder.options | {place.option})
