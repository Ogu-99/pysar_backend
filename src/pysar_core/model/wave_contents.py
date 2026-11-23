"""Read and edit waves and wave-sound entries inside archive files.

Removing content updates numeric references and provenance in the same history edit. Raw Wii waves are rebuilt with
their owning files. Read-only queries avoid retaining parsed contents.
"""

import copy
from collections.abc import Iterable, Iterator, Sized
from typing import TYPE_CHECKING, Any

from pysar_core.codec import nw4r as wii_audio
from pysar_core.errors import EditError, InUseError, NotFoundError, UnsupportedError, WriteError
from pysar_core.formats import FileKind
from pysar_core.formats.nitro.sbnk import SNDInstParam
from pysar_core.formats.nw import wsd
from pysar_core.formats.nw.common import INVALID_ID
from pysar_core.formats.nw4r import rwav
from pysar_core.formats.nw4r.rbnk import Rbnk
from pysar_core.formats.nw4r.rwav import WaveInfo
from pysar_core.formats.nw4r.rwsd import Rwsd, Wsd
from pysar_core.formats.support import platform_named
from pysar_core.model import provenance, wave_archive_lists, wave_systems
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.edit_checks import check_references_to, index_of
from pysar_core.model.files import Peeked, RawWaveData, Serialized, SoundFile, StoredFile, WaveArchive
from pysar_core.model.history import History
from pysar_core.model.items import WaveSound, describe, in_use_error
from pysar_core.model.sources.files import stored_contents
from pysar_core.model.wave_archive_numbers import relayout_wave_ids, slot_files, slots_of, wave_archives_named_by
from pysar_core.sounds import SoundFormats, WaveReference, sound_formats

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

WaveSoundEntry = Wsd | wsd.WaveSound
WAVE_USERS = (FileKind.BANK, FileKind.WAVE_SOUND)
WavePosition = tuple[SoundFile, int]


def add_wave(archive: "SoundArchive", wave_archive: WaveArchive, wave: bytes) -> int:
    """Append a wave file and return its index. The edit also records provenance."""
    _check_wave(archive, wave)
    wave_list = _wave_list(archive, wave_archive, editing=True)
    with archive.history.edit("Add wave"):
        wave_list.insert(archive.history, len(wave_list), wave)
        provenance.mark_wave(archive, wave_archive, len(wave_list) - 1)

    return len(wave_list) - 1


def replace_wave(archive: "SoundArchive", wave_archive: WaveArchive, index: int, wave: bytes) -> None:
    """Replace one wave file without changing its index or references."""
    _check_wave(archive, wave)
    wave_list = _wave_list(archive, wave_archive, editing=True)
    _check_index(wave_list, index, "wave")
    with archive.history.edit("Replace wave"):
        wave_list.replace(archive.history, index, wave)


def remove_wave(
    archive: "SoundArchive", wave_archive: WaveArchive, index: int, *, replacement: int | None = None
) -> None:
    """Remove a wave and update every reference to later indices.

    Args:
        replacement: Index before removal of the wave that should replace existing references. None refuses removal
            when a reference remains.

    Raises:
        InUseError: If references remain and no replacement is supplied.
    """
    wave_list = _wave_list(archive, wave_archive, editing=True)
    _check_index(wave_list, index, "wave")
    if replacement is not None:
        _check_index(wave_list, replacement, "wave")
        if replacement == index:
            raise EditError(f"replacement wave index {replacement!r} matches the removed wave")

    references = list(wave_list.references())
    users = [reference for reference in references if reference.wave_index == index]
    if users and replacement is None:
        if len(users) > 1:
            count = f"{len(users)} instrument regions or notes"
        else:
            count = "1 instrument region or note"

        raise InUseError(f"wave {index!r} is still played by {count}", item=wave_list[index], users=users)

    with archive.history.edit("Remove wave"):
        for reference in references:
            played = reference.wave_index
            if played == INVALID_ID:
                continue

            if played == index and replacement is not None:
                played = replacement

            if played > index:
                played -= 1

            archive.history.set(reference, "wave_index", played)

        wave_list.delete(archive.history, index)
        provenance.renumber_waves(archive, wave_archive, index)


def set_wave_loop(archive: "SoundArchive", wave_archive: WaveArchive, index: int, loop: tuple[int, int] | None) -> None:
    """Change a wave loop without re-encoding its samples.

    Samples after the end are retained only when the destination format supports them.

    Args:
        loop: Start-inclusive and end-exclusive sample-frame indices. None disables looping.
    """
    wave_list = _wave_list(archive, wave_archive, editing=False)
    _check_index(wave_list, index, "wave")
    formats = sound_formats(archive.family, archive.platform)
    try:
        looped = formats.wave_with_loop(wave_list[index], loop)
    except ValueError as error:
        raise EditError(f"cannot set loop {loop!r} on wave {index!r} of {describe(wave_archive)}") from error

    replace_wave(archive, wave_archive, index, looped)


def _check_wave(archive: "SoundArchive", data: bytes) -> None:
    formats = sound_formats(archive.family, archive.platform)
    family, platform = formats.wave_platform(data)
    if family is not archive.family or platform is not archive.platform:
        actual = platform_named(family, platform)
        expected = platform_named(archive.family, archive.platform)
        raise EditError(f"wave platform must be {expected!r}, got {actual!r}")


def waves(archive: "SoundArchive", wave_archive: WaveArchive) -> list[bytes]:
    """Return independent wave-file bytes for each stored wave. Use the editing functions to change them."""
    wave_list = _wave_list(archive, wave_archive, editing=False)
    return [wave_list[index] for index in range(len(wave_list))]


def wave(archive: "SoundArchive", wave_archive: WaveArchive, index: int) -> bytes:
    """Return one wave as complete wave-file bytes. Missing indices raise NotFoundError."""
    wave_list = _wave_list(archive, wave_archive, editing=False)
    if not 0 <= index < len(wave_list):
        raise NotFoundError(f"wave index {index!r} is outside {describe(wave_archive)} with {len(wave_list)!r} waves")

    return wave_list[index]


def wave_count(archive: "SoundArchive", wave_archive: WaveArchive) -> int:
    """Count waves without constructing standalone wave files."""
    if capabilities_of(archive).wave_systems:
        return len(wave_systems.records_of(archive, wave_archive))

    return len(_wave_list(archive, wave_archive, editing=False))


def required_wave_count(archive: "SoundArchive", wave_archive: WaveArchive) -> int:
    """Return one plus the highest referenced wave index or zero when no waves are referenced."""
    _, played = wave_usage(archive, wave_archive)
    return max(played, default=-1) + 1


def game_waves(archive: "SoundArchive", wave_archive: WaveArchive) -> frozenset[int]:
    """Return wave indices that are not marked as added by every file using the archive."""
    if archive.provenance.added(wave_archive):
        return frozenset()

    owners = archive.files_using(wave_archive)
    added = archive.provenance.added_wave
    return frozenset(
        index
        for index in range(wave_count(archive, wave_archive))
        if not owners or not all(added(owner, index) for owner in owners)
    )


class WaveArchiveUsers:
    """Collect files using each wave archive for one read-only operation.

    Includes group copies. The archive must remain unchanged while this index is used.
    """

    def __init__(self, archive: "SoundArchive") -> None:
        wave_archives = archive.wave_archives
        self.numbers = {id(each): index for index, each in enumerate(wave_archives)}
        self._files: dict[int, list[SoundFile]] = {}
        newer = capabilities_of(archive).wave_archive_items
        capabilities = capabilities_of(archive)
        if capabilities.bank_wave_archive_slots or capabilities.wave_systems:
            for wave_archive in wave_archives:
                files = slot_files(archive, wave_archive)
                self._files[id(wave_archive)] = files

            return

        count = len(wave_archives)
        for file in archive.files_and_copies():
            played: set[int] = set()
            if file.wave_archive is not None:
                played.add(id(file.wave_archive))

            named = wave_archives_named_by(file) if newer else frozenset()
            played.update(id(wave_archives[index]) for index in named if index < count)
            for key in played:
                self._files.setdefault(key, []).append(file)

    def of(self, wave_archive: WaveArchive) -> list[SoundFile]:
        """Return the collected files using this wave archive."""
        return self._files.get(id(wave_archive), [])


def wave_usage(
    archive: "SoundArchive",
    wave_archive: WaveArchive,
    peeked: Peeked | None = None,
    users: WaveArchiveUsers | None = None,
) -> tuple[int, set[int]]:
    """Return the wave count and referenced indices.

    Args:
        peeked: Parsed files shared within an operation. The archive must remain unchanged during that operation.
        users: Optional file-usage index shared across wave archives.
    """
    if capabilities_of(archive).wave_systems:
        from pysar_core.model.stored_waves import wave_players

        played = {index for (stored, index) in wave_players(archive) if stored is wave_archive}
        return wave_count(archive, wave_archive), played

    wave_list = _wave_list(archive, wave_archive, editing=False, peeked=peeked, users=users)
    played = {reference.wave_index for reference in wave_list.references()}
    return len(wave_list), played - {INVALID_ID}


def wave_users(archive: "SoundArchive", wave_archive: WaveArchive, index: int) -> list[WaveReference]:
    """Return the instrument regions and notes referencing one wave index."""
    references = _wave_references(archive, wave_archive, editing=False)
    return [reference for reference in references if reference.wave_index == index]


def wave_user_positions(archive: "SoundArchive", wave_archive: WaveArchive, index: int) -> list[WavePosition]:
    """Return file identities and reference positions for one wave.

    Positions refer to wave_references_in() order. They remain usable after reparsing an unchanged file.
    """
    number = None
    if capabilities_of(archive).wave_archive_items:
        number = index_of(archive.wave_archives, wave_archive)

    named = sound_formats(archive.family, archive.platform).named_wave_archive
    positions = []
    for file in files_using(archive, wave_archive):
        parsed = _contents(file, editing=False)
        references = wave_references_in(archive, parsed)
        slots = _slots(archive, file, wave_archive)
        for position, reference in enumerate(references):
            if slots is not None:
                names_it = _in_slots(reference, slots)
            else:
                names_it = number is None or named(reference) == number

            if names_it and reference.wave_index == index:
                positions.append((file, position))

    return positions


def wave_references(archive: "SoundArchive", wave_archive: WaveArchive) -> Iterator[WaveReference]:
    """Iterate references to waves in this archive."""
    return _wave_references(archive, wave_archive, editing=False)


def files_using(
    archive: "SoundArchive", wave_archive: WaveArchive, users: WaveArchiveUsers | None = None
) -> list[SoundFile]:
    """Return files using this wave archive including group copies."""
    if users is not None:
        return users.of(wave_archive)

    return archive.files_using(wave_archive, copies=True)


def wave_references_in(archive: "SoundArchive", contents: object) -> Iterator[WaveReference]:
    """Iterate wave references in a parsed bank or wave-sound file using its family numbering."""
    formats = sound_formats(archive.family, archive.platform)
    return iter(formats.wave_references(contents))


class _ArchiveWaves:
    def __init__(
        self,
        archive: "SoundArchive",
        wave_archive: WaveArchive,
        *,
        editing: bool,
        peeked: Peeked | None,
        users: WaveArchiveUsers | None,
    ) -> None:
        if wave_archive.is_empty and not editing:
            contents = stored_contents(archive, wave_archive, wave_archive)
        elif wave_archive.is_empty and wave_archive.is_external:
            contents = _held_contents(archive, wave_archive)
        else:
            contents = _contents(wave_archive, editing, peeked)

        self.formats = sound_formats(archive.family, archive.platform)
        files = self.formats.wave_archive_files(contents)
        if files is None:
            raise EditError(f"cannot read waves from {describe(wave_archive)} because it is not a wave archive")

        self.archive = archive
        self.wave_archive = wave_archive
        self.editing = editing
        self.peeked = peeked
        self.users = users
        self.files = files

    def __len__(self) -> int:
        return len(self.files)

    def __getitem__(self, index: int) -> bytes:
        return bytes(self.formats.wave_file(self.files[index]))

    def references(self) -> Iterator[WaveReference]:
        archive, wave_archive = self.archive, self.wave_archive
        editing, peeked, users = self.editing, self.peeked, self.users
        return _wave_references(archive, wave_archive, editing, peeked, users)

    def insert(self, history: History, index: int, wave: bytes) -> None:
        history.insert(self.files, index, self.formats.archived_wave(wave))

    def replace(self, history: History, index: int, wave: bytes) -> None:
        history.replace(self.files, index, self.formats.archived_wave(wave))

    def delete(self, history: History, index: int) -> None:
        history.delete(self.files, index)
        if capabilities_of(self.archive).wave_archive_items:
            for file in files_using(self.archive, self.wave_archive):
                relayout_wave_ids(history, file.contents)


class _RawWaves:
    def __init__(
        self,
        archive: "SoundArchive",
        raw: RawWaveData,
        *,
        editing: bool,
        peeked: Peeked | None,
        users: WaveArchiveUsers | None,
    ) -> None:
        self.archive = archive
        self.raw = raw
        self.files = files_using(archive, raw, users)
        self.parsed: list[Rbnk | Rwsd] = []
        self.infos: list[WaveInfo] = []
        for file in self.files:
            contents = _contents(file, editing, peeked)
            if not isinstance(contents, Rbnk | Rwsd) or contents.waves is None:
                raise EditError(f"file {describe(file)} uses raw wave data without wave descriptions")

            if not self.parsed:
                self.infos = contents.waves
            elif contents.waves != self.infos:
                raise EditError(f"wave descriptions in {describe(file)} disagree with another raw wave data user")

            self.parsed.append(contents)

        if not self.parsed:
            raise EditError("cannot read raw waves without a file describing them")

    def __len__(self) -> int:
        return len(self.infos)

    def __getitem__(self, index: int) -> bytes:
        return rwav.write(self.wave(index))

    def references(self) -> Iterator[WaveReference]:
        return _references_in(self.archive, self.parsed)

    def wave(self, index: int) -> rwav.Rwav:
        return wii_audio.embedded_wave(self.infos[index], self.raw.samples)

    def insert(self, history: History, index: int, wave: bytes) -> None:
        waves = self._waves()
        waves.insert(index, rwav.read(wave))
        self._store(history, waves)

    def replace(self, history: History, index: int, wave: bytes) -> None:
        waves = self._waves()
        waves[index] = rwav.read(wave)
        self._store(history, waves)

    def delete(self, history: History, index: int) -> None:
        waves = self._waves()
        del waves[index]
        self._store(history, waves)

    def _waves(self) -> list[rwav.Rwav]:
        return [self.wave(index) for index in range(len(self))]

    def _store(self, history: History, waves: list[rwav.Rwav]) -> None:
        infos, samples = wii_audio.pack_waves(waves)
        described = [copy.deepcopy(infos) for _ in self.parsed]
        for contents, own_infos in zip(self.parsed, described, strict=True):
            history.set(contents, "waves", own_infos)

        # Some older Wii formats reject wave properties only when their metadata is serialized.
        serialized = Serialized()
        for file in self.files:
            try:
                serialized.data(file)
            except (WriteError, UnsupportedError) as error:
                raise EditError(f"cannot store raw wave descriptions in {describe(file)}") from error

        self.raw.replace_data(samples, history)
        self.infos = described[0]


def _wave_list(
    archive: "SoundArchive",
    wave_archive: WaveArchive,
    *,
    editing: bool,
    peeked: Peeked | None = None,
    users: WaveArchiveUsers | None = None,
) -> _ArchiveWaves | _RawWaves:
    if editing:
        check_references_to(archive, wave_archive)

    if isinstance(wave_archive, RawWaveData):
        return _RawWaves(archive, wave_archive, editing=editing, peeked=peeked, users=users)

    return _ArchiveWaves(archive, wave_archive, editing=editing, peeked=peeked, users=users)


def _wave_references(
    archive: "SoundArchive",
    wave_archive: WaveArchive,
    editing: bool,
    peeked: Peeked | None = None,
    users: WaveArchiveUsers | None = None,
) -> Iterator[WaveReference]:
    files = files_using(archive, wave_archive, users)
    if capabilities_of(archive).bank_wave_archive_slots:
        return _slot_references(archive, wave_archive, files, editing, peeked)

    parsed = (_contents(file, editing, peeked) for file in files)
    references = _references_in(archive, parsed)
    if not capabilities_of(archive).wave_archive_items:
        return references

    if users is not None:
        index = users.numbers[id(wave_archive)]
    else:
        index = index_of(archive.wave_archives, wave_archive)

    named = sound_formats(archive.family, archive.platform).named_wave_archive
    return (reference for reference in references if named(reference) == index)


def _slot_references(
    archive: "SoundArchive", wave_archive: WaveArchive, files: list[SoundFile], editing: bool, peeked: Peeked | None
) -> Iterator[WaveReference]:
    for file in files:
        slots = _slots(archive, file, wave_archive)
        parsed = [_contents(file, editing, peeked)]
        for reference in _references_in(archive, parsed):
            if slots is None or _in_slots(reference, slots):
                yield reference


def _slots(archive: "SoundArchive", file: SoundFile, wave_archive: WaveArchive) -> frozenset[int] | None:
    if not capabilities_of(archive).bank_wave_archive_slots:
        return None

    return slots_of(archive, file, wave_archive)


def _in_slots(reference: WaveReference, slots: frozenset[int]) -> bool:
    return isinstance(reference, SNDInstParam) and reference.wave_arc_index in slots


def _references_in(archive: "SoundArchive", parsed: Iterable[object]) -> Iterator[WaveReference]:
    # Group copies can share references. Retain each object to prevent ID reuse during this traversal.
    seen: dict[int, WaveReference] = {}
    for contents in parsed:
        for reference in wave_references_in(archive, contents):
            if id(reference) not in seen:
                seen[id(reference)] = reference
                yield reference


def add_wave_sound_entry(archive: "SoundArchive", file: SoundFile, entry: WaveSoundEntry) -> int:
    """Append an entry and matching copies to its group files.

    Args:
        entry: A parsed entry for the destination family. Ownership transfers to the main file. Group files get deep
            copies.

    Returns:
        The appended entry index.
    """
    check_references_to(archive, file)
    copies = archive.group_copies(file)
    if any(stored.wave_archive is not file.wave_archive for stored in copies):
        raise EditError("cannot add an entry when group copies use different wave archives")

    entry_lists = _wave_sound_entry_lists([file, *copies])
    entry_type = formats_of(file).WAVE_SOUND_ENTRY
    if not isinstance(entry, entry_type):
        raise EditError(f"wave sound entry must be {entry_type.__name__!r}, got {type(entry).__name__!r}")

    with archive.history.edit("Add wave sound entry"):
        named = wave_archives_named_by(file)
        archive.history.append(entry_lists[0], entry)
        for entry_list in entry_lists[1:]:
            archive.history.append(entry_list, copy.deepcopy(entry))

        index = len(entry_lists[0]) - 1
        provenance.mark_wave_sound_entry(archive, file, index)
        wave_archive_lists.follow(archive, file, named)

    return index


def remove_wave_sound_entry(archive: "SoundArchive", file: SoundFile, index: int) -> None:
    """Remove an unused entry and update later sound indices and provenance."""
    check_references_to(archive, file)
    files = [file, *archive.group_copies(file)]
    entry_lists = _wave_sound_entry_lists(files)
    _check_index(entry_lists[0], index, "wave sound entry")

    sounds = [sound for sound in archive.sounds if isinstance(sound, WaveSound) and sound.file is file]
    users = [sound for sound in sounds if sound.index == index]
    if users:
        raise in_use_error(entry_lists[0][index], users)

    with archive.history.edit("Remove wave sound entry"):
        named = wave_archives_named_by(file)
        for sound in sounds:
            if sound.index > index:
                archive.history.set(sound, "index", sound.index - 1)

        for entry_list in entry_lists:
            archive.history.delete(entry_list, index)

        for stored in files:
            relayout_wave_ids(archive.history, stored.contents)

        provenance.renumber_wave_sound_entries(archive, file, index)
        wave_archive_lists.follow(archive, file, named)


def wave_sound_entry_count(file: SoundFile) -> int:
    """Count entries without retaining a newly parsed file."""
    return len(wave_sound_entries_in(file, file.peek_contents()))


def wave_sound_entries_in(file: StoredFile, contents: object) -> list[Any]:
    """Return the mutable entry list from parsed wave-sound data. Other file kinds raise EditError."""
    entries = formats_of(file).wave_sound_entries(contents)
    if entries is None:
        raise EditError(f"cannot read wave sound entries from {describe(file)}")

    return entries


def game_entries(archive: "SoundArchive", file: SoundFile) -> frozenset[int]:
    """Return entry indices not marked as editor additions."""
    added = archive.provenance.added_wave_sound_entry
    count = wave_sound_entry_count(file)
    return frozenset(index for index in range(count) if not added(file, index))


def _wave_sound_entry_lists(files: list[SoundFile]) -> list[list[Any]]:
    entry_lists = [wave_sound_entries_in(stored, stored.contents) for stored in files]
    if any(len(entry_list) != len(entry_lists[0]) for entry_list in entry_lists):
        raise EditError("cannot edit wave sound entries when group copies have different entry counts")

    return entry_lists


def _held_contents(archive: "SoundArchive", wave_archive: WaveArchive) -> Any:
    """Load an external wave archive for editing. Saving writes it back to its external path."""
    if not archive.hold_external_data(wave_archive):
        raise NotFoundError(f"cannot edit {describe(wave_archive)}: {wave_archive.external_path!r} is missing")

    return wave_archive.contents


def _contents(stored: StoredFile, editing: bool, peeked: Peeked | None = None) -> Any:
    if editing:
        return stored.contents

    if peeked is not None:
        return peeked.contents(stored)

    return stored.peek_contents()


def formats_of(file: StoredFile) -> SoundFormats:
    """Select sound adapters from a file header or its declared metadata."""
    detected = file.detected
    if detected is None:
        raise EditError(f"cannot select sound adapters for the unknown format of {describe(file)}")

    return sound_formats(detected.family, detected.platform)


def _check_index(items: Sized, index: int, what: str) -> None:
    if not 0 <= index < len(items):
        raise EditError(f"{what} index {index!r} is outside the {len(items)!r} stored entries")
