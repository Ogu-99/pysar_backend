"""Load NintendoWare archives into editable model objects.

load() resolves item and file IDs, attaches embedded group data, and records
layout exceptions for saving. Truncated archives retain file locations so
external group files can supply the missing bytes.
"""

from collections import Counter
from typing import TYPE_CHECKING, Any

from pysar_core.binary import BinaryReader, Buffer, view_of
from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.formats import FileKind
from pysar_core.formats.detection import detect
from pysar_core.formats.nw import grp, sar
from pysar_core.formats.nw.common import (
    INVALID_ID,
    NULL_TYPE,
    ElementType,
    FileHeader,
    ItemType,
    SizedReference,
)
from pysar_core.formats.nw.grp import GroupItemInfoEx, LoadFlag
from pysar_core.formats.nw.sar import (
    OPTION_STRING_ID,
    ExternalFileInfo,
    FileInfo,
    GroupInfo,
    InternalFileInfo,
    SoundArchivePlayerInfo,
    StreamSoundInfo,
    WaveArchiveInfo,
)
from pysar_core.model.files import SoundFile, WaveArchive
from pysar_core.model.items import (
    DEFAULT_STREAM_BUFFER_TIMES,
    Group,
    GroupItem,
    GroupLoad,
    PlayerLimits,
)
from pysar_core.model.loaders import loaded_target, lookup
from pysar_core.model.nw.common import (
    EMPTY_LOAD_IDS,
    group_is_linked,
    groups_using_files,
    item_of,
    loaded_item,
    unread_buffer_times,
)
from pysar_core.model.nw.layout import CutGroup, FileGroups, Layout, record_layout
from pysar_core.model.nw.loading_items import (
    NAME_ONLY,
    WAVE_ARCHIVE_OPTIONS,
    ItemLoader,
    check_options,
)
from pysar_core.model.nw.versions import file_versions
from pysar_core.versions import Version

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


def load(archive: "SoundArchive", data: Buffer) -> None:
    data = view_of(data).cast("B")
    loaded = sar.read(data)
    loader = _Loader(loaded)
    loader.fill(archive)
    record_layout(archive, loader.layout)

    readable = file_versions(loaded.version)
    target = loaded_target(archive, loaded.version, readable)
    if loader.group_versions:
        version = loader.group_versions.most_common(1)[0][0]
        target = target.with_version(FileKind.GROUP, version)

    archive.target = target
    header = FileHeader.read(BinaryReader(data), sar.KIND, unstored=sar.ANY_CUT)
    archive.trailer = bytes(data[header.file_size :])


class _Loader:
    def __init__(self, loaded: sar.SoundArchive) -> None:
        self.loaded = loaded
        self.info = loaded.info
        self.file_data = view_of(loaded.file_data)
        # Group-file IDs occupy None slots in the shared file table.
        self.files: list[SoundFile | WaveArchive | None] = []
        self.group_versions: Counter[Version] = Counter()
        self.cut = loaded.cut_file_block_size is not None
        self.cut_off: dict[int, SizedReference] = {}
        self.layout = Layout(prefetch_room=loaded.prefetch_room)
        self.group_files: dict[int, grp.Group] = {}
        # Offsets are relative to the FILE body, indexed by group file ID.
        # A linked item has no location.
        self.item_places: dict[int, list[tuple[int, int] | None]] = {}
        # First locations avoid comparing shared group data byte by byte.
        self.places: dict[int, tuple[int, int] | None] = {}
        self.embedded_located: dict[int, bool] = {}
        self.null_located: set[int] = set()
        self.empty_loads = False
        self.items = ItemLoader(loaded, self.files)

    def fill(self, archive: "SoundArchive") -> None:
        info, items = self.info, self.items
        archive.players = [items.player(player) for player in info.players.items]

        self.read_files()
        archive.files = [file for file in self.files if isinstance(file, SoundFile)]
        archive.wave_archives = [
            items.stored(item.file_id, WaveArchive, "wave archive")
            for item in info.wave_archives.items
        ]
        archive.banks = [items.bank(bank, archive) for bank in info.banks.items]
        archive.sounds = [items.sound(sound, archive) for sound in info.sounds.items]
        archive.sound_sets = [
            items.sound_set(sound_set, archive) for sound_set in info.sound_groups.items
        ]
        self.read_groups(archive)

        archive.limits = self.limits(info.player_info)
        if self.loaded.strings is None:
            archive.names_left_out = True
            self.make_up_names(archive)

        self.record_files(archive)

    def limits(self, info: SoundArchivePlayerInfo) -> PlayerLimits:
        check_options(info.options, set(), "player info")
        # Older games use the default regardless of the stored value.
        version = self.loaded.version
        buffer_times = DEFAULT_STREAM_BUFFER_TIMES
        if sar.STREAM_BUFFER_TIMES.available_in(version):
            buffer_times = info.stream_buffer_times
        elif info.stream_buffer_times != unread_buffer_times(version):
            self.layout.unread_buffer_times = info.stream_buffer_times

        return PlayerLimits(
            sequence_sounds=info.sequence_sound_count,
            sequence_tracks=info.sequence_track_count,
            stream_sounds=info.stream_sound_count,
            stream_tracks=info.stream_track_count,
            stream_channels=info.stream_channel_count,
            wave_sounds=info.wave_sound_count,
            wave_tracks=info.wave_track_count,
            stream_buffer_times=buffer_times,
        )

    def read_files(self) -> None:
        info = self.info
        # Read group order: a shared file is stored in its first group.
        stored = [
            group.file_id for group in info.groups.items if group.file_id != INVALID_ID
        ]
        for file_id in stored:
            self.read_group_file(file_id)

        group_files = {*stored, *self.unstored_group_places()}

        # Before 2.3, only embedded sequences have file-table locations. Other
        # embedded data must be recovered from the groups.
        embedded: dict[int, bytes | memoryview] = {}
        for group_file_id, contents in self.group_files.items():
            places = self.item_places[group_file_id]
            for item, place in zip(contents.items, places, strict=True):
                if item.file is not None and item.file_id not in embedded:
                    embedded[item.file_id] = item.file
                    self.places[item.file_id] = place

        self.embedded_located = self.embedded_locations(embedded)
        wave_archive_files = {item.file_id: item for item in info.wave_archives.items}
        for file_id, file_info in enumerate(info.files.items):
            file = None
            if file_id not in group_files:
                wave_archive = wave_archive_files.get(file_id)
                file = self.file(file_id, file_info, wave_archive, embedded)

            self.files.append(file)

    def read_groups(self, archive: "SoundArchive") -> None:
        groups = self.info.groups.items
        archive.groups = [Group(self.loaded.name(group.options)) for group in groups]
        for group, group_info in zip(archive.groups, groups, strict=True):
            self.fill_group(group, group_info, archive)

        cut_groups = self.layout.cut_groups
        placed = {id(file) for cut in cut_groups for file, _, _ in cut.files}
        for file_id in self.cut_off:
            if id(self.files[file_id]) not in placed:
                raise UnsupportedError(
                    f"file {file_id!r} lies after the archive, outside any group"
                )

    def record_files(self, archive: "SoundArchive") -> None:
        layout = self.layout
        layout.null_locations = {
            file
            for file_id in self.null_located
            if (file := self.files[file_id]) is not None
        }
        layout.embedded_locations = {
            file: located
            for file_id, located in self.embedded_located.items()
            if (file := self.files[file_id]) is not None
        }
        version = self.loaded.version
        last = self.stream_files_last()
        if last is not None and last != sar.STREAM_FILES_LAST.available_in(version):
            layout.stream_files_last = last

        if not sar.FILE_GROUPS.available_in(version):
            return

        users = groups_using_files(archive)
        for file_id, file_info in enumerate(self.info.files.items):
            location = file_info.location
            file = self.files[file_id]
            if file is None or not isinstance(location, InternalFileInfo):
                continue

            groups = archive.groups
            ids = location.groups.ids
            listed = [item_of(groups, item_id, ItemType.GROUP) for item_id in ids]
            found = users.get(id(file), [])
            layout.file_groups[file] = FileGroups(listed, found)

    def stream_files_last(self) -> bool | None:
        streamed = set()
        for sound in self.info.sounds.items:
            detail = sound.detail
            if isinstance(detail, StreamSoundInfo):
                streamed.add(sound.file_id)
                if detail.prefetch_file_id != INVALID_ID:
                    streamed.add(detail.prefetch_file_id)

        if not streamed:
            return None

        count = len(self.info.files.items)
        return streamed == set(range(count - len(streamed), count))

    def unstored_group_places(self) -> list[int]:
        """Unstored groups occupy null file-table slots after the previous
        group.

        An archive with no stored groups has no such slots.
        """
        groups = self.info.groups.items
        if all(group.file_id == INVALID_ID for group in groups):
            return []

        places = []
        previous = None
        for group in groups:
            if group.file_id != INVALID_ID:
                previous = group.file_id
                continue

            if previous is None:
                raise UnsupportedError("archive has stored groups but its first group is unstored")

            previous += 1
            if not _points_nowhere(self.file_location(previous)):
                raise UnsupportedError(f"unstored group has no null location at file ID {previous!r}")

            places.append(previous)

        return places

    def embedded_locations(self, embedded: dict[int, bytes | memoryview]) -> dict[int, bool]:
        located = {}
        for file_id, data in embedded.items():
            if _kind_of(data) is not FileKind.SEQUENCE:
                location = self.file_location(file_id)
                internal = isinstance(location, InternalFileInfo)
                located[file_id] = internal and not _points_nowhere(location)

        return located

    def make_up_names(self, archive: "SoundArchive") -> None:
        """Keep stripped name slots using stable generated names."""
        info = self.info
        kinds: list[tuple[str, list[Any], list[Any]]] = [
            ("SOUND", archive.sounds, info.sounds.items),
            ("SOUND_SET", archive.sound_sets, info.sound_groups.items),
            ("BANK", archive.banks, info.banks.items),
            ("PLAYER", archive.players, info.players.items),
            ("GROUP", archive.groups, info.groups.items),
            ("WAVE_ARCHIVE", archive.wave_archives, info.wave_archives.items),
        ]
        for kind, items, infos in kinds:
            for number, (item, item_info) in enumerate(zip(items, infos, strict=True)):
                if OPTION_STRING_ID in item_info.options:
                    item.name = f"{kind}_{number}"

    def file(
        self,
        file_id: int,
        file_info: FileInfo,
        wave_archive: WaveArchiveInfo | None,
        embedded: dict[int, bytes | memoryview],
    ) -> SoundFile | WaveArchive:
        check_options(file_info.options, set(), "a file")
        location = file_info.location
        data: memoryview | bytes = embedded.get(file_id, b"")
        external_path = None
        if isinstance(location, ExternalFileInfo):
            external_path = location.path
        elif isinstance(location, InternalFileInfo) and location.location.is_null:
            self.null_located.add(file_id)
        elif isinstance(location, InternalFileInfo):
            stored = self.internal_data(location.location, ElementType.BYTE_STREAM)
            if stored is None:
                self.cut_off[file_id] = location.location
            else:
                data = stored
                place = location.location
                self.places[file_id] = (place.offset, place.size)

        if wave_archive is None:
            return SoundFile(data, external_path=external_path)

        check_options(wave_archive.options, WAVE_ARCHIVE_OPTIONS, "a wave archive")
        return WaveArchive(
            data,
            name=self.loaded.name(wave_archive.options),
            external_path=external_path,
            load_individually=wave_archive.load_individually,
        )

    def internal_data(self, location: SizedReference, type_id: int) -> memoryview | None:
        """Return None for data beyond the end of a truncated archive."""
        if location.is_null:
            raise UnsupportedError("cannot read file data from a null FILE location")

        if location.type_id != type_id:
            raise UnsupportedError(
                f"file at offset {location.offset!r} has reference type "
                f"{location.type_id!r}, expected {int(type_id)!r}"
            )

        if self.cut and location.offset >= len(self.file_data):
            return None

        end = location.offset + location.size
        if location.offset < 0 or end > len(self.file_data):
            raise FormatError(
                f"file range {location.offset!r}..{end!r} exceeds the "
                f"{len(self.file_data)!r}-byte FILE body"
            )

        return self.file_data[location.offset : end]

    def read_group_file(self, file_id: int) -> None:
        location = self.group_location(file_id)
        data = self.internal_data(location, NULL_TYPE)
        if data is not None:
            contents = grp.read(data)
            self.group_files[file_id] = contents
            self.group_versions[contents.version] += 1
            self.item_places[file_id] = [
                None if place is None else (location.offset + place[0], place[1])
                for place in grp.embedded_files(data)
            ]

    def file_location(self, file_id: int) -> InternalFileInfo | ExternalFileInfo | None:
        return lookup(self.info.files.items, file_id, "file").location

    def group_location(self, file_id: int) -> SizedReference:
        location = self.file_location(file_id)
        if not isinstance(location, InternalFileInfo):
            raise UnsupportedError(
                f"group file {file_id!r} has no internal FILE location"
            )

        return location.location

    def fill_group(self, group: Group, info: GroupInfo, archive: "SoundArchive") -> None:
        check_options(info.options, NAME_ONLY, "a group")
        if info.file_id == INVALID_ID:
            group.stored = False
            return

        contents = self.group_files.get(info.file_id)
        if contents is None:
            location = self.group_location(info.file_id)
            self.layout.cut_groups.append(self.cut_group(group, location))
            return

        group.linked = group_is_linked(contents)
        places = self.item_places[info.file_id]
        for item, place in zip(contents.items, places, strict=True):
            file = self.group_file_of(item.file_id)
            entry = GroupItem(file)
            if item.file is not None and not self.holds(file, item, place):
                entry.copy = type(file)(item.file)

            group.items.append(entry)

        loads = contents.archive_items
        group.loads = [self.group_load(load, archive) for load in loads]

    def group_file_of(self, file_id: int) -> SoundFile | WaveArchive:
        file = lookup(self.files, file_id, "file")
        if file is None:
            raise FormatError(f"group item refers to group file ID {file_id!r}")

        return file

    def holds(
        self,
        file: SoundFile | WaveArchive,
        item: grp.GroupItem,
        place: tuple[int, int] | None,
    ) -> bool:
        """Matching locations avoid comparing embedded files byte by byte."""
        if place is not None and self.places.get(item.file_id) == place:
            return True

        return item.file is not None and file.has_data(item.file)

    def group_load(self, load: GroupItemInfoEx, archive: "SoundArchive") -> GroupLoad:
        parts = LoadFlag(load.load_flag)
        if load.item_id not in EMPTY_LOAD_IDS:
            return GroupLoad(loaded_item(archive, load.item_id), parts)

        layout = self.layout
        if self.empty_loads and load.item_id != layout.empty_load_id:
            raise UnsupportedError(
                f"group loads encode an empty item in two ways: "
                f"{load.item_id!r} and {layout.empty_load_id!r}"
            )

        self.empty_loads = True
        layout.empty_load_id = load.item_id
        return GroupLoad(None, parts)

    def cut_group(self, group: Group, location: SizedReference) -> CutGroup:
        start, end = location.offset, location.offset + location.size
        inside = sorted(
            (file_location.offset, file_id)
            for file_id, file_location in self.cut_off.items()
            if start <= file_location.offset < end
        )
        files = []
        for offset, file_id in inside:
            file = self.group_file_of(file_id)
            group.items.append(GroupItem(file))
            size = self.cut_off[file_id].size
            files.append((file, offset - start, size))

        return CutGroup(group, location.size, files)


def _points_nowhere(location: InternalFileInfo | ExternalFileInfo | None) -> bool:
    return isinstance(location, InternalFileInfo) and location.location.is_null


def _kind_of(data: Buffer) -> FileKind | None:
    try:
        return detect(data).kind
    except FormatError:
        return None
