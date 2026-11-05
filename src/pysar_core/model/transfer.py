"""Copy archive items together with their file dependencies.

copy_items() records one edit in the target archive. Source and target must share a platform and format family.
Dependencies can reuse equivalent target items. Copies within one archive share dependencies except bank files.

Stored settings keep their values across version differences. Validation reports settings the target cannot store.
DS sequence-archive sounds retain their shared file and join a corresponding sound set.
"""

import copy
from collections.abc import Mapping, Sequence
from typing import Any, TypeVar

from pysar_core.errors import EditError, PysarCoreError, RenderError
from pysar_core.filesystem import StrPath
from pysar_core.formats import FileKind
from pysar_core.formats.jaudio import ibnk, wsys
from pysar_core.formats.nw.common import ItemType, make_item_id
from pysar_core.model import group_loads, sources
from pysar_core.model.archive import SoundArchive
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.edit_checks import check_references_to
from pysar_core.model.external_files import ExternalFiles, path_parts
from pysar_core.model.files import RawWaveData, SoundFile, StoredFile, WaveArchive
from pysar_core.model.items import Bank, Group, Player, SequenceSound, Sound, SoundSet, StreamSound, describe
from pysar_core.model.limits import make_room
from pysar_core.model.nitro.sequences import sequence_archive_of
from pysar_core.model.wave_archive_numbers import wave_archives_named_by
from pysar_core.model.wave_systems import bank_systems
from pysar_core.platform import Family
from pysar_core.sounds.nw import wave_archive_index, wave_ids_in

Copyable = Sound | Bank | Player | WaveArchive
C = TypeVar("C", bound=Copyable)


def copy_items(
    source: SoundArchive,
    items: Sequence[C],
    target: SoundArchive,
    *,
    groups: Sequence[Group] = (),
    players: Mapping[Player, Player] | None = None,
    directory: ExternalFiles | StrPath | None = None,
) -> list[C]:
    """Copy items and dependencies in one target edit.

    Args:
        groups: Target groups that store or load the copied resources.
        players: Explicit source-player to target-player substitutions.
        directory: Source companion search locations. None uses the source archive folders.

    Returns:
        Copies in input order.

    Raises:
        EditError: If JAudio resource IDs or companion paths conflict with different target data.
    """
    if source.platform is not target.platform:
        raise EditError(f"cannot copy items from platform {source.platform.value!r} to {target.platform.value!r}")

    if source.family is not target.family:
        raise EditError(
            f"cannot copy items from family {source.family.display_name!r} to {target.family.display_name!r}"
        )

    for item in items:
        check_references_to(source, item)
    for group in groups:
        check_references_to(target, group)

    if source is not target and source.family in (Family.JAUDIO1, Family.JAUDIO2):
        _check_jaudio_conflicts(source, items, target, directory)

    copier = _Copier(source, target, directory)
    for player, instead in (players or {}).items():
        check_references_to(source, player)
        check_references_to(target, instead)
        copier.memo[id(player)] = instead

    with target.history.edit(f"Copy {len(items)} items"):
        copies = [_as_copy_of(item, copier.copy(item)) for item in items]
        stores_files = capabilities_of(target).stores(Group, "items")
        for group in groups:
            for stored in copier.stored_files if stores_files else []:
                target.add_to_group(group, stored)

            for copied in [] if stores_files else copies:
                if not isinstance(copied, Player):
                    group_loads.load(target, group, copied)

        for copied in copies:
            if isinstance(copied, Sound):
                make_room(target, copied)

    return copies


def _as_copy_of(item: C, copied: Copyable) -> C:
    if not isinstance(copied, type(item)):
        raise TypeError(f"copying {describe(item)} produced a different type: {describe(copied)}")

    return copied


def _check_jaudio_conflicts(
    source: SoundArchive, items: Sequence[Copyable], target: SoundArchive, directory: ExternalFiles | StrPath | None
) -> None:
    registered: dict[tuple[FileKind, int], bytes] = {}
    paths: dict[str, bytes] = {}
    for archive, files, search in (
        (source, _jaudio_dependencies(source, items), directory),
        (target, [*target.files, *target.wave_archives], None),
    ):
        bank_files = {id(bank.file) for bank in archive.banks}
        for file in files:
            if file.external_path is not None:
                path = "/".join(path_parts(file.external_path)).casefold()
                if archive is target and path not in paths:
                    continue
                try:
                    data = sources.stored_file_data(archive, file, search)
                except RenderError:
                    # Unavailable companions stay unresolved and do not overwrite target data.
                    continue
                previous = paths.setdefault(path, data)
                if previous != data:
                    raise EditError(f"cannot copy conflicting JAudio companion path {file.external_path!r}")
                continue

            kind = FileKind.BANK if id(file) in bank_files else file.kind
            if kind is FileKind.BANK and id(file) not in bank_files:
                continue
            if file.is_empty or kind not in (FileKind.BANK, FileKind.WAVE_SYSTEM):
                continue
            try:
                data = file.data
                number = ibnk.bank_number(data) if kind is FileKind.BANK else wsys.read(data).wsys_id
            except PysarCoreError as error:
                raise EditError(f"cannot check JAudio resource ID for {describe(file)}") from error
            key = kind, number
            if archive is target and key not in registered:
                continue
            previous = registered.setdefault(key, data)
            if previous != data:
                label = "bank" if kind is FileKind.BANK else "wave-system"
                raise EditError(f"cannot copy conflicting JAudio {label} ID {number!r}")


def _jaudio_dependencies(source: SoundArchive, items: Sequence[Copyable]) -> list[StoredFile]:
    dependencies: dict[int, StoredFile] = {}
    waiting: list[object] = list(items)
    seen: set[int] = set()
    while waiting:
        item = waiting.pop()
        if item is None or id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, Sound):
            waiting.append(item.file)
            if isinstance(item, SequenceSound):
                waiting.extend(item.banks)
            elif isinstance(item, StreamSound):
                waiting.append(item.prefetch)
        elif isinstance(item, Bank):
            waiting.extend([item.file, item.wave_system, *item.wave_archives])
            if capabilities_of(source).wave_system_ids:
                waiting.extend(bank_systems(source, item))
        elif isinstance(item, StoredFile):
            dependencies[id(item)] = item

    return list(dependencies.values())


class _Copier:
    def __init__(self, source: SoundArchive, target: SoundArchive, directory: ExternalFiles | StrPath | None) -> None:
        self.source = source
        self.target = target
        self.directory = directory
        self.memo: dict[int, Any] = {}
        self.stored_files: list[SoundFile | WaveArchive] = []
        self.sets: dict[int, SoundSet] = {}

    def copy(self, item: Copyable) -> Copyable:
        copied: Copyable | None = self.memo.get(id(item))
        if copied is not None and copied is not item:
            return copied

        if isinstance(item, WaveArchive):
            copied = self._wave_archive(item)
            self.memo[id(item)] = copied
            return copied

        if isinstance(item, Bank):
            # An explicitly copied bank needs independently editable instrument data.
            if item.file is not None:
                self.memo[id(item.file)] = self._file(item.file)
            self._need_all([item.wave_system, *item.wave_archives])
            if capabilities_of(self.source).wave_system_ids:
                self._need_all(bank_systems(self.source, item))
        elif isinstance(item, Sound):
            self._need_all([item.player, item.file])
            if isinstance(item, StreamSound):
                self._need(item.prefetch)

            if isinstance(item, SequenceSound):
                self._need_all(item.banks)

        copied = self._add_copy(item)
        if isinstance(item, Sound) and isinstance(copied, Sound):
            self._join_sequence_archive(item, copied)

        return copied

    def _join_sequence_archive(self, sound: Sound, copied: Sound) -> None:
        sound_set = sequence_archive_of(self.source, sound)
        if sound_set is None:
            return

        target_set = self.sets.get(id(sound_set))
        if target_set is None:
            target_set = sound_set
            if self.source is not self.target:
                target_set = SoundSet(sound_set.name)
                if target_set.name is not None:
                    name = self.target.free_name(target_set, target_set.name)
                    target_set.name = name

                self.target.add(target_set)

            self.sets[id(sound_set)] = target_set

        self.target.history.append(target_set.sounds, copied)

    def _need(self, item: object) -> None:
        if item is None or id(item) in self.memo:
            return

        if self.source is self.target:
            self.memo[id(item)] = item
        elif isinstance(item, Player):
            player = self.target.player(item.name) if item.name else None
            self.memo[id(item)] = player or self._add_copy(item)
        elif isinstance(item, Bank):
            bank = self._same_bank(item)
            if bank is None:
                self._need_all([item.file, item.wave_system, *item.wave_archives])
                if capabilities_of(self.source).wave_system_ids:
                    self._need_all(bank_systems(self.source, item))
                bank = self._add_copy(item)

            self.memo[id(item)] = bank
        elif isinstance(item, WaveArchive):
            wave_archive = self._same_wave_archive(item)
            self.memo[id(item)] = wave_archive or self._wave_archive(item)
        elif isinstance(item, SoundFile):
            self.memo[id(item)] = self._file(item)

    def _need_all(self, items: Sequence[object]) -> None:
        for item in items:
            self._need(item)

    def _add_copy(self, item: C) -> C:
        copied = copy.deepcopy(item, self.memo)
        if copied.name is not None:
            copied.name = self.target.free_name(copied, copied.name)

        self.target.add(copied)
        return copied

    def _file(self, file: SoundFile) -> SoundFile:
        if file.external_path is not None:
            copied = SoundFile(
                self._external_data(file),
                external_path=file.external_path,
                external_size=file.external_size,
                declared=file.declared,
            )
            self.target.add(copied)
            return copied

        self._need(file.wave_archive)
        wave_archive = self.memo.get(id(file.wave_archive))
        named = sorted(wave_archives_named_by(file))
        if named and named[-1] >= len(self.source.wave_archives):
            raise EditError(
                f"cannot copy file referencing wave archive {named[-1]!r}: source has {len(self.source.wave_archives)}"
            )

        self._need_all([self.source.wave_archives[number] for number in named])
        data = sources.stored_file_data(self.source, file, self.directory)
        copied = SoundFile(data, wave_archive=wave_archive, declared=file.declared)
        if named:
            self._renumber_wave_archives(copied)

        self.target.add(copied)
        self.stored_files.append(copied)
        return copied

    def _external_data(self, file: StoredFile) -> bytes:
        try:
            return sources.stored_file_data(self.source, file, self.directory)
        except RenderError:
            return b""

    def _renumber_wave_archives(self, file: SoundFile) -> None:
        numbers = {id(each): number for number, each in enumerate(self.target.wave_archives)}
        contents = file.contents
        for wave_id in wave_ids_in(contents):
            number = wave_archive_index(wave_id)
            if number is not None:
                copied = self.memo[id(self.source.wave_archives[number])]
                item_id = make_item_id(ItemType.WAVE_ARCHIVE, numbers[id(copied)])
                wave_id.wave_archive_id = item_id

        # The detached copy can rebuild its wave table without recording an edit.
        contents.layout.wave_ids = []

    def _wave_archive(self, wave_archive: WaveArchive) -> WaveArchive:
        if isinstance(wave_archive, RawWaveData):
            copied: WaveArchive = RawWaveData(wave_archive.samples)
        elif wave_archive.external_path is not None:
            copied = WaveArchive(
                self._external_data(wave_archive),
                name=wave_archive.name,
                external_path=wave_archive.external_path,
                load_individually=wave_archive.load_individually,
                declared=wave_archive.declared,
            )
        else:
            data = sources.stored_file_data(self.source, wave_archive, self.directory)
            copied = WaveArchive(
                data,
                name=wave_archive.name,
                load_individually=wave_archive.load_individually,
                declared=wave_archive.declared,
            )

        copied.external_size = wave_archive.external_size
        if copied.name is not None:
            copied.name = self.target.free_name(copied, copied.name)

        self.target.add(copied)
        stored = copied.external_path is None
        if stored and capabilities_of(self.target).wave_archive_items:
            self.stored_files.append(copied)

        return copied

    def _same_bank(self, bank: Bank) -> Bank | None:
        same = self.target.bank(bank.name) if bank.name else None
        if same is None or bank.file is None or same.file is None:
            return None

        slots = (bank.wave_archive_slots, len(bank.wave_archives))
        if slots != (same.wave_archive_slots, len(same.wave_archives)):
            return None

        pairs = zip(bank.wave_archives, same.wave_archives, strict=True)
        if not all(_same_data(mine, theirs) for mine, theirs in pairs):
            return None

        systems = (bank.wave_system, same.wave_system)
        if (systems[0] is not None or systems[1] is not None) and (
            systems[0] is None or systems[1] is None or not _same_data(systems[0], systems[1])
        ):
            return None

        if capabilities_of(self.source).wave_system_ids:
            source_systems = bank_systems(self.source, bank)
            target_systems = bank_systems(self.target, same)
            if len(source_systems) != len(target_systems):
                return None
            if not all(_same_data(first, second) for first, second in zip(source_systems, target_systems, strict=True)):
                return None

        return same if self._plays_alike(bank.file, same.file) else None

    def _plays_alike(self, file: SoundFile, other: SoundFile) -> bool:
        if not _same_data(file, other):
            return False

        if file.wave_archive is not None or other.wave_archive is not None:
            waves, other_waves = file.wave_archive, other.wave_archive
            return waves is not None and other_waves is not None and _same_data(waves, other_waves)

        theirs = self.target.wave_archives
        return all(
            number < len(theirs)
            and number < len(self.source.wave_archives)
            and _same_data(self.source.wave_archives[number], theirs[number])
            for number in wave_archives_named_by(file)
        )

    def _same_wave_archive(self, wave_archive: WaveArchive) -> WaveArchive | None:
        if wave_archive.name is None:
            return None

        for each in self.target.wave_archives:
            if each.name == wave_archive.name and _same_data(each, wave_archive):
                return each

        return None


def _same_data(first: StoredFile, second: StoredFile) -> bool:
    if first.is_empty or second.is_empty:
        return False

    return first.size == second.size and first.data == second.data
