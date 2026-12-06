"""Choose the fix for each finding of a diagnosis.

fix_for() returns the strongest fix the evidence allows: a certain one for storage defects, one that copies values from
a reference archive for lost data, or an unambiguous guess. Items match their counterparts in a reference archive by
name, and unnamed items by position.
"""

from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any, TypeVar

from pysar_core.errors import ArgumentError, PysarCoreError
from pysar_core.formats.nw import bnk, stp
from pysar_core.formats.nw.common import ItemType, split_item_id
from pysar_core.formats.nw4r import file_layout, rwar
from pysar_core.game_audio.alto.collections import STALE_PREFETCH
from pysar_core.game_audio.alto.resources import layout_of
from pysar_core.model.diagnosis.checks import NW_FAMILIES, read_prefetch
from pysar_core.model.files import SoundFile, StoredFile, WaveArchive
from pysar_core.model.findings import Certainty, Finding, Fix
from pysar_core.model.items import (
    Bank,
    Group,
    GroupLoad,
    Player,
    SequenceSound,
    Sound,
    SoundSet,
    StreamSound,
    called,
    describe,
)

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

Fixer = Callable[["SoundArchive", Finding, "SoundArchive | None"], Fix | None]
NamedItem = Sound | SoundSet | Bank | Player | Group | WaveArchive
T = TypeVar("T")
# What saving does about the defects it repairs on its own. Their findings only say what's wrong.
_SAVING = {
    "file-location-type": "Saving writes the usual reference type.",
    "file-groups-table-missing": "Saving writes the list of groups again.",
    "file-location-outside": "Saving stores the group's copy in the archive's file data.",
    "archive-truncated": "Saving writes the archive in full.",
    "archive-version": "Saving writes the usual version.",
}


def fix_for(archive: "SoundArchive", finding: Finding, reference: "SoundArchive | None") -> Fix | None:
    fixer = _FIXERS.get(finding.kind)
    return None if fixer is None else fixer(archive, finding, reference)


def counterpart(item: Any, source: "SoundArchive", target: "SoundArchive") -> Any:
    """Find the item of target that matches an item of source, or None.

    Named items match by name and must be unique there. Unnamed items match the unnamed item at the same position.
    """
    positions = [index for index, each in enumerate(source.list_of(item)) if each is item]
    if not positions:
        return None

    candidates = target.list_of(item)
    name = getattr(item, "name", None)
    if name is not None:
        same = [each for each in candidates if each.name == name]
        return same[0] if len(same) == 1 else None

    (position,) = positions
    if position < len(candidates) and candidates[position].name is None:
        return candidates[position]

    return None


def _only(finding: Finding, kind: type[T]) -> T:
    (item,) = finding.items
    if not isinstance(item, kind):
        raise TypeError(f"finding {finding.kind!r} is about a {type(item).__name__!r}, expected {kind.__name__!r}")

    return item


def _count(number: int, noun: str) -> str:
    """Like "1 bank slot" or "3 bank slots" """
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _saved_into_container(archive: "SoundArchive", finding: Finding, reference: "SoundArchive | None") -> Fix | None:
    if archive.opened_from is None:
        return None

    return Fix(
        "Saving into the ROM gives the archive its own place.",
        Certainty.CERTAIN,
        lambda _: ["The archive will get its own place in the ROM when saved into it."],
    )


def _names(archive: "SoundArchive", finding: Finding, reference: "SoundArchive | None") -> Fix | None:
    """Copy the names of every list whose length matches the reference archive's."""
    if reference is None:
        return None

    lists = [
        name
        for name in ("sounds", "banks", "wave_archives", "players", "groups", "sound_sets")
        if len(getattr(archive, name)) == len(getattr(reference, name))
    ]
    if not lists:
        return None

    def apply(archive: "SoundArchive") -> list[str]:
        count = 0
        for name in lists:
            for item, original in zip(getattr(archive, name), getattr(reference, name), strict=True):
                if item.name != original.name:
                    archive.history.set(item, "name", original.name)
                    count += 1

        return [f"Restored {_count(count, 'name')} from the original archive."]

    return Fix("Copy the names from the original archive by position.", Certainty.REFERENCE, apply)


def _player(archive: "SoundArchive", finding: Finding, reference: "SoundArchive | None") -> Fix | None:
    sound = _only(finding, Sound)
    if reference is None:
        return None

    match = counterpart(sound, archive, reference)
    if not isinstance(match, Sound) or match.player is None:
        return None

    player = counterpart(match.player, reference, archive)
    if player is None:
        return None

    def apply(archive: "SoundArchive") -> list[str]:
        archive.set(sound, player=player)
        return [f"Set the player of {_named(sound)} to {_named(player)}."]

    return Fix("Copy the player from the original archive.", Certainty.REFERENCE, apply)


def _renamed(archive: "SoundArchive", finding: Finding, reference: "SoundArchive | None") -> Fix | None:
    items = finding.items[1:]
    if not items:
        return None

    def apply(archive: "SoundArchive") -> list[str]:
        changes = []
        for item in items:
            if not isinstance(item, NamedItem) or item.name is None:
                raise TypeError(f"finding {finding.kind!r} is about {item!r}, expected a named item")

            old = item.name
            archive.history.set(item, "name", archive.free_name(item, old))
            changes.append(f"Renamed a duplicate {old} to {item.name}.")

        return changes

    return Fix(
        "Give the later ones free names like the first with a number. Game code that looks them up by name may find "
        "another one.",
        Certainty.GUESS,
        apply,
    )


def _prefetch_copy(archive: "SoundArchive", finding: Finding, reference: "SoundArchive | None") -> Fix:
    # The copy only caches the start of the stream file, so building it again changes no audio the stream holds.
    sound = _only(finding, StreamSound)
    resource, stream = finding.data["resource"], finding.data["stream"]

    def apply(target: "SoundArchive") -> list[str]:
        collection = layout_of(target)
        found = None if collection is None else collection.entry_of(sound)
        if found is None:
            raise ArgumentError(f"{describe(sound)} is no longer an entry of {resource}")
        # Saving builds a prefetch copy again for every entry whose recording isn't the one it opened with. It reads
        # the stream file's samples, so they're held first.
        if not target.hold_external_data(found[1].file):
            raise ArgumentError(f"{stream} is missing, so the prefetch copy can't be built")
        target.history.set(found[1], "opened", object())
        return [f"The prefetch copy of {found[1].name} in {resource} will be built from {stream} when saving."]

    return Fix(f"Build the prefetch copy again from {stream}.", Certainty.CERTAIN, apply)


def _saved(archive: "SoundArchive", finding: Finding, reference: "SoundArchive | None") -> Fix:
    # The model has no place for the defect, so the archive is already repaired. Saving writes the repair.
    file_id = finding.data.get("file_id")
    what = "The archive" if file_id is None else f"File {file_id}"
    return Fix(
        _SAVING.get(finding.kind, "Saving writes it in the usual layout."),
        Certainty.CERTAIN,
        lambda _: [f"{what} will be written in the usual layout when the archive is saved."],
    )


def _rewrite(archive: "SoundArchive", finding: Finding, reference: "SoundArchive | None") -> Fix | None:
    (owner,) = finding.items
    file = _file_of(owner)
    if file is None:
        return None

    def apply(archive: "SoundArchive") -> list[str]:
        file.replace_data(_rewritten(finding.kind, file.data), archive.history)
        return [f"Rewrote the file of {called(owner)} in the usual layout."]

    return Fix("Rewrite the file in the usual layout. What the game plays stays the same.", Certainty.CERTAIN, apply)


def _rewritten(kind: str, data: bytes) -> bytes:
    if kind == "bank-null-references":
        return bnk.write(bnk.read(data))

    contents, _ = read_prefetch(data)
    return stp.write(contents)


def _no_prefetch(archive: "SoundArchive", finding: Finding, reference: "SoundArchive | None") -> Fix:
    sound = _only(finding, StreamSound)

    def apply(archive: "SoundArchive") -> list[str]:
        archive.history.set(sound, "prefetch", None)
        return [f"{_named(sound)} plays without its prefetch file."]

    return Fix("Play the stream file without the prefetch file made from another one.", Certainty.CERTAIN, apply)


def _trim(archive: "SoundArchive", finding: Finding, reference: "SoundArchive | None") -> Fix:
    file = _only(finding, StoredFile)
    size = finding.data["size"]

    def apply(archive: "SoundArchive") -> list[str]:
        trimmed = file.data[:size]
        file.replace_data(trimmed, archive.history)
        # Groups that embed the file kept a separate copy while the sizes differed. Equal bytes can share again.
        for entry in archive.group_items():
            if entry.file is file and entry.copy is not None and entry.copy.has_data(trimmed):
                archive.history.set(entry, "copy", None)

        return [f"Dropped the padding counted in the size of {_named(file)}."]

    return Fix("Drop the padding bytes from the file's size.", Certainty.CERTAIN, apply)


def _count_padding(archive: "SoundArchive", finding: Finding, reference: "SoundArchive | None") -> Fix | None:
    file = finding.items[0] if finding.items else None
    if not isinstance(file, StoredFile):
        return None

    users = finding.items[1:]
    owner = f"the file of {called(users[0])}" if users else _named(file)

    def apply(archive: "SoundArchive") -> list[str]:
        file.replace_data(file_layout.with_padding_counted(file.data), archive.history)
        return [f"Counted the padding in the block sizes of {owner}."]

    return Fix(
        "Count the padding in the blocks' own sizes. What the game plays stays the same.", Certainty.CERTAIN, apply
    )


def _locate_waves(archive: "SoundArchive", finding: Finding, reference: "SoundArchive | None") -> Fix | None:
    file = finding.items[0] if finding.items else None
    if not isinstance(file, WaveArchive):
        return None

    users = finding.items[1:]
    owner = f"the wave archive of {called(users[0])}" if users else "a wave archive"
    waves = _count(finding.data["waves"], "wave")

    def apply(archive: "SoundArchive") -> list[str]:
        file.replace_data(rwar.with_waves_located(file.data), archive.history)
        return [f"Pointed {waves} of {owner} at the samples."]

    return Fix("Point each wave at its own samples. The game then plays it from its start.", Certainty.CERTAIN, apply)


def _wave_archive_name(archive: "SoundArchive", finding: Finding, reference: "SoundArchive | None") -> Fix:
    wave_archive = _only(finding, WaveArchive)
    name = finding.data["name"]

    def apply(archive: "SoundArchive") -> list[str]:
        # Other wave archives may hold this name until their own fixes run, so skip the uniqueness check of rename().
        archive.history.set(wave_archive, "name", name)
        return [f"Named the wave archive {name} again." if name else "Removed the invented name of a wave archive."]

    return Fix("Use the name from the original archive.", Certainty.REFERENCE, apply)


def _group_loads(archive: "SoundArchive", finding: Finding, reference: "SoundArchive | None") -> Fix | None:
    group = _only(finding, Group)
    match = None if reference is None else counterpart(group, archive, reference)
    if not isinstance(match, Group) or not match.loads:
        return None

    loads = _mapped([load.item for load in match.loads], reference, archive)
    if loads is None:
        return None

    def apply(archive: "SoundArchive") -> list[str]:
        archive.set(group, loads=[GroupLoad(item, load.parts) for item, load in zip(loads, match.loads, strict=True)])
        names = _listed(item for item in loads if item is not None)
        return [f"Restored the {_count(len(loads), 'item')} {called(group)} loads: {names}."]

    return Fix(
        f"Copy the list of {_count(len(loads), 'loaded item')} from the original archive.", Certainty.REFERENCE, apply
    )


def _wave_archives(archive: "SoundArchive", finding: Finding, reference: "SoundArchive | None") -> Fix | None:
    (owner,) = finding.items
    if not isinstance(owner, Bank | SoundSet):
        return None
    match = None if reference is None else counterpart(owner, archive, reference)
    restored = None
    if isinstance(match, Bank | SoundSet):
        restored = _mapped(match.wave_archives, reference, archive)

    if restored is not None and len(restored) == len(finding.data["ids"]):
        description = f"Copy {_count(len(restored), 'wave archive')} from the original archive."
        return _wave_archive_fix(owner, restored, description, Certainty.REFERENCE)

    guessed = None
    if isinstance(owner, Bank) and archive.family in NW_FAMILIES:
        guessed = _guessed_wave_archives(archive, owner, finding)

    if guessed is None:
        return None

    description = (
        f"Use the {len(guessed)} wave archives the bank's own file plays from. Their number matches the lost list, "
        "but their order is inferred."
    )
    return _wave_archive_fix(owner, guessed, description, Certainty.GUESS)


def _wave_archive_fix(owner: Bank | SoundSet, wave_archives: list[Any], description: str, certainty: Certainty) -> Fix:
    def apply(archive: "SoundArchive") -> list[str]:
        archive.set(owner, wave_archives=list(wave_archives))
        names = _listed(wave_archives)
        return [f"Set the wave archives of {_named(owner)} to {names}."]

    return Fix(description, certainty, apply)


def _guessed_wave_archives(archive: "SoundArchive", bank: Bank, finding: Finding) -> list[WaveArchive] | None:
    """Infer a bank's lost list from the wave archives its file plays from.

    Retail banks often list fewer wave archives than they play from, so this only fires when the count stored with the
    lost list equals the number the file uses, and every entry that survived sits where the file's order puts it.
    """
    if bank.file is None or bank.file.is_empty:
        return None

    try:
        contents = bnk.read(bank.file.data)
    except PysarCoreError:
        return None

    used = list(dict.fromkeys(wave_id.wave_archive_id for wave_id in bnk.wave_ids_of(contents).table))
    ids: list[int] = finding.data["ids"]
    lost = set(finding.data["dangling"])
    kept = [item_id for position, item_id in enumerate(ids) if position not in lost]
    if len(used) != len(ids) or [item_id for position, item_id in enumerate(used) if position not in lost] != kept:
        return None

    found = []
    for item_id in used:
        split = split_item_id(item_id)
        if split is None or split[0] is not ItemType.WAVE_ARCHIVE or not 0 <= split[1] < len(archive.wave_archives):
            return None

        found.append(archive.wave_archives[split[1]])

    return found


def _banks(archive: "SoundArchive", finding: Finding, reference: "SoundArchive | None") -> Fix | None:
    sound = _only(finding, SequenceSound)
    match = None if reference is None else counterpart(sound, archive, reference)
    if not isinstance(match, SequenceSound) or len(match.banks) != len(finding.data["ids"]):
        return None

    banks = _mapped(match.banks, reference, archive)
    if banks is None:
        return None

    def apply(archive: "SoundArchive") -> list[str]:
        archive.set(sound, banks=list(banks))
        names = _listed(banks)
        return [f"Set the banks of {_named(sound)} to {names}."]

    return Fix(f"Copy {_count(len(banks), 'bank slot')} from the original archive.", Certainty.REFERENCE, apply)


def _file_data(archive: "SoundArchive", finding: Finding, reference: "SoundArchive | None") -> Fix | None:
    if reference is None or not finding.items:
        return None

    file = finding.items[0]
    if not isinstance(file, StoredFile):
        return None

    source = _reference_file(archive, file, reference)
    if source is None or source.is_empty:
        return None

    def apply(archive: "SoundArchive") -> list[str]:
        file.replace_data(source.data, archive.history)
        # Loading read where sequences start from the lost data. The original archive knows.
        for sound in archive.sounds:
            match = counterpart(sound, archive, reference) if sound.file is file else None
            if isinstance(sound, SequenceSound) and isinstance(match, SequenceSound):
                archive.set(sound, start_offset=match.start_offset, track_flags=match.track_flags)

        return [f"Restored {source.size} bytes of {_named(file)} from the original archive."]

    return Fix("Copy the file's data from the original archive.", Certainty.REFERENCE, apply)


def _reference_file(archive: "SoundArchive", file: StoredFile, reference: "SoundArchive") -> StoredFile | None:
    """Find the file a reference archive uses where this archive uses file.

    Files whose users have no counterpart, like JAudio banks named after an ID that the damage changed, match the file
    at the same position when both archives list as many files.
    """
    found = _used_file(archive, file, reference)
    if found is not None:
        return found

    files, originals = archive.list_of(file), reference.list_of(file)
    positions = [index for index, each in enumerate(files) if each is file]
    if len(files) != len(originals) or len(positions) != 1:
        return None

    original: StoredFile = originals[positions[0]]
    return original


def _used_file(archive: "SoundArchive", file: StoredFile, reference: "SoundArchive") -> StoredFile | None:
    if isinstance(file, WaveArchive):
        match = counterpart(file, archive, reference)
        return match if isinstance(match, WaveArchive) else None

    for bank in archive.banks:
        if bank.file is file:
            match = counterpart(bank, archive, reference)
            return match.file if isinstance(match, Bank) else None

    for sound in archive.sounds:
        for name in ("file", "prefetch"):
            if getattr(sound, name, None) is file:
                match = counterpart(sound, archive, reference)
                return getattr(match, name, None)

    for sound_set in archive.sound_sets:
        if sound_set.file is file:
            match = counterpart(sound_set, archive, reference)
            return match.file if isinstance(match, SoundSet) else None

    return None


def _mapped(items: list[Any], source: "SoundArchive | None", target: "SoundArchive") -> list[Any] | None:
    """Map items of source to target. None when any item has no counterpart."""
    if source is None:
        return None

    mapped = []
    for item in items:
        match = None if item is None else counterpart(item, source, target)
        if item is not None and match is None:
            return None

        mapped.append(match)

    return mapped


def _file_of(owner: object) -> SoundFile | None:
    if isinstance(owner, Bank):
        return owner.file

    if isinstance(owner, StreamSound):
        return owner.prefetch

    return None


def _named(item: object) -> str:
    if isinstance(item, StoredFile) and getattr(item, "name", None) is None:
        return "the file"

    return called(item)


def _listed(items: Iterable[object]) -> str:
    """Like "BANK_A, BANK_B and none": the names of items, or none for an empty slot."""
    names = ["none" if item is None else getattr(item, "name", None) or called(item) for item in items]
    if len(names) < 2:
        return names[0] if names else "none"

    return f"{', '.join(names[:-1])} and {names[-1]}"


_FIXERS: dict[str, Fixer] = {
    "file-location-type": _saved,
    "file-groups-table-missing": _saved,
    "file-location-outside": _saved,
    "archive-truncated": _saved,
    "archive-version": _saved,
    "archive-layout": _saved,
    "rom-entry-overlap": _saved_into_container,
    "names-unreadable": _names,
    "dangling-name": _names,
    "dangling-player": _player,
    "dangling-group-load": _group_loads,
    "file-unreadable": _file_data,
    "file-truncated": _file_data,
    "duplicate-name": _renamed,
    "group-load-list-missing": _group_loads,
    "dangling-wave-archive": _wave_archives,
    "dangling-bank": _banks,
    "file-outside-archive": _file_data,
    "file-size-padding": _trim,
    "block-size-padding": _count_padding,
    "wave-data-location": _locate_waves,
    "bank-null-references": _rewrite,
    "prefetch-version": _rewrite,
    "prefetch-sample-layout": _rewrite,
    "prefetch-checksum": _no_prefetch,
    "wave-archive-name": _wave_archive_name,
    STALE_PREFETCH: _prefetch_copy,
}
