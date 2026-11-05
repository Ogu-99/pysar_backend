"""Load Wii RSAR tables into editable archive objects.

load() resolves numeric references and shared wave data, then records the
original layout for saving. It also translates old stream channel masks and
beta sequence track allocation into the model's settings.
"""

from typing import TYPE_CHECKING, Any, TypeVar

from pysar_core.binary import BinaryReader, Buffer, view_of
from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.formats import pysar_trailer
from pysar_core.formats.nw4r import rsar
from pysar_core.formats.nw4r.file_layout import BLOCK_HEADER_SIZE, FileHeader
from pysar_core.formats.nw4r.rsar import (
    NO_STRING,
    STREAM_CHANNEL_COUNTS,
    FileInfo,
    FilePos,
    GroupInfo,
    GroupItemInfo,
    PlayerInfo,
    Rsar,
    SeqSoundInfo,
    Sound3DParam,
    SoundArchivePlayerInfo,
    SoundCommonInfo,
    StrmSoundInfo,
)
from pysar_core.model.capabilities import WII_DECAY_RATIO_STEPS
from pysar_core.model.files import SoundFile, StoredFile, WaveArchive
from pysar_core.model.items import (
    Bank,
    Group,
    GroupItem,
    Player,
    PlayerLimits,
    SequenceSound,
    Sound,
    Sound3D,
    StreamSound,
    WaveSound,
)
from pysar_core.model.loaders import loaded_target, lookup
from pysar_core.model.nw4r.common import (
    ChannelMasks,
    LoadedGroup,
    Source,
    hidden_group,
    sources,
)
from pysar_core.model.nw4r.file_block import (
    Location,
    item_lists,
    same_objects,
    wave_archive_of,
)
from pysar_core.model.nw4r.sequences import starts_on_alloctrack, tracks_from_sequence
from pysar_core.model.nw4r.trailer import provenance_of
from pysar_core.model.nw4r.versions import file_versions
from pysar_core.model.nw4r.wave_files import waves_for
from pysar_core.sequence.commands import FIRST_TRACK
from pysar_core.versions import Version

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

StoredT = TypeVar("StoredT", bound=StoredFile)


def load(archive: "SoundArchive", data: Buffer) -> None:
    data = view_of(data).cast("B")
    loaded = rsar.read(data)
    header = FileHeader.read(BinaryReader(data), rsar.MAGIC, rsar.VERSIONS)
    for group_id, info in enumerate(loaded.groups):
        if info.ext_file_path is not None:
            raise UnsupportedError(f"external Wii group {group_id} is unsupported: {info.ext_file_path!r}")

    archive.players = [_load_player(loaded, player) for player in loaded.players]
    loader = _Loader(loaded, view_of(loaded.file_data))
    archive.files = [
        loader.load_file(file_id, info) for file_id, info in enumerate(loaded.files)
    ]
    archive.banks = [
        Bank(loaded.name(bank.string_id), lookup(archive.files, bank.file_id, "file"))
        for bank in loaded.banks
    ]

    channel_masks: ChannelMasks = {}
    archive.sounds = [
        _load_sound(loaded, info, archive, channel_masks) for info in loaded.sounds
    ]
    if starts_on_alloctrack(loaded.version):
        _take_tracks_from_sequences(archive)

    loaded_groups = _load_groups(loaded, loader, archive)
    archive.groups = [loaded_group.group for loaded_group in loaded_groups]

    # Group copies can introduce wave archives absent from the primary files.
    archive.wave_archives = list(loader.wave_archives.values())

    # Beta players derive allocation themselves. Keep model defaults for them.
    if rsar.PLAYER_LIMITS.available_in(loaded.version):
        archive.limits = _load_limits(loaded.player_info)

    sources[archive] = Source(
        rsar=loaded,
        groups=loaded_groups,
        hidden=_loaded_hidden_group(loaded, archive),
        item_lists=item_lists(archive),
        snapshots=loader.snapshots,
        channel_masks=channel_masks,
    )
    readable = file_versions(loaded.version)
    archive.target = loaded_target(archive, loaded.version, readable)
    _read_trailer(archive, bytes(data[header.file_size :]))


class _Loader:
    def __init__(self, loaded: Rsar, file_data: memoryview) -> None:
        self.loaded = loaded
        self.file_data = file_data
        self.wave_archives: dict[Location, WaveArchive] = {}
        self.snapshots: dict[int, tuple[StoredFile, object]] = {}
        # Identical spans need no byte comparison when resolving group copies.
        self.locations: dict[int, Location] = {}
        self.same_wave_archive = self._link_wave_locations()

    def load_file(self, file_id: int, info: FileInfo) -> SoundFile:
        if info.ext_file_path is not None:
            return SoundFile(
                external_path=info.ext_file_path, external_size=info.file_size
            )

        if not info.file_pos_table:
            if info.file_size:
                raise UnsupportedError(
                    f"file {file_id} declares {info.file_size} bytes "
                    "but has no group position"
                )

            return self._remember(SoundFile(self.file_data[0:0]))

        # The first position supplies the data used outside a specific group.
        group, item = self._first_position(file_id, info.file_pos_table)
        data = self._data(group, item)
        file = SoundFile(data, wave_archive=self._wave_archive(group, item))
        self.locations[id(file)] = Location(group.offset + item.offset, item.size)
        return self._remember(file)

    def load_group_item(self, group: GroupInfo, item: GroupItemInfo, files: list[SoundFile]) -> GroupItem:
        file = lookup(files, item.file_id, "file")
        data = self._data(group, item)
        wave_archive = self._wave_archive(group, item)

        location = Location(group.offset + item.offset, item.size)
        same_place = self.locations.get(id(file)) == location
        if (same_place or file.has_data(data)) and wave_archive is file.wave_archive:
            return GroupItem(file)

        copy = SoundFile(data, wave_archive=wave_archive)
        return GroupItem(file, self._remember(copy))

    def _first_position(self, file_id: int, positions: list[FilePos]) -> tuple[GroupInfo, GroupItemInfo]:
        position = positions[0]
        group = lookup(self.loaded.groups, position.group_id, "group")
        item = lookup(group.items, position.index, "group item")
        if item.file_id != file_id:
            raise FormatError(
                f"file {file_id} points to group {position.group_id} "
                f"item {position.index}, "
                f"which belongs to file {item.file_id}"
            )

        return group, item

    def _link_wave_locations(self) -> dict[Location, Location]:
        # Merge repeated storage of one file's waves so edits reach every copy.
        # Equal wave data belonging to unrelated files stays independent.
        places: dict[int, list[tuple[GroupInfo, GroupItemInfo]]] = {}
        for group in self.loaded.groups:
            for item in group.items:
                places.setdefault(item.file_id, []).append((group, item))

        links: dict[Location, Location] = {}

        def first(location: Location) -> Location:
            while location in links:
                location = links[location]

            return location

        compared: dict[tuple[Location, Location], bool] = {}
        for file_id, info in enumerate(self.loaded.files):
            if info.ext_file_path is not None or not info.file_pos_table:
                continue

            own = self._wave_location(
                *self._first_position(file_id, info.file_pos_table)
            )
            if own is None:
                continue

            for group, item in places.get(file_id, []):
                location = self._wave_location(group, item)
                if location is None or first(location) == first(own):
                    continue

                # Many files share large wave archives. Compare each span pair
                # once, using bytes for the faster memcmp-based comparison.
                key = (own, location)
                if key not in compared:
                    same = own.size == location.size
                    if same:
                        same = bytes(self._slice(own)) == bytes(self._slice(location))

                    compared[key] = same

                if compared[key]:
                    links[first(location)] = first(own)

        return {location: first(location) for location in links}

    def _data(self, group: GroupInfo, item: GroupItemInfo) -> memoryview:
        if not item.size:
            return self.file_data[0:0]

        # Stored offsets include the FILE header, which file_data omits.
        offset = group.offset + item.offset - BLOCK_HEADER_SIZE
        return self._slice(Location(offset, item.size))

    def _wave_archive(self, group: GroupInfo, item: GroupItemInfo) -> WaveArchive | None:
        location = self._wave_location(group, item)
        if location is None:
            return None

        location = self.same_wave_archive.get(location, location)
        wave_archive = self.wave_archives.get(location)
        if wave_archive is None:
            waves = waves_for(self._data(group, item), self._slice(location))
            wave_archive = self._remember(waves)
            self.wave_archives[location] = wave_archive

        return wave_archive

    def _wave_location(self, group: GroupInfo, item: GroupItemInfo) -> Location | None:
        if not item.wave_data_size:
            return None

        offset = group.wave_data_offset + item.wave_data_offset - BLOCK_HEADER_SIZE
        return Location(offset, item.wave_data_size)

    def _slice(self, location: Location) -> memoryview:
        offset, size = location
        if offset < 0 or offset + size > len(self.file_data):
            raise FormatError(
                f"group data span ({offset}, {size}) is outside the FILE body "
                f"of {len(self.file_data)} bytes"
            )

        return self.file_data[offset : offset + size]

    def _remember(self, file: StoredT) -> StoredT:
        self.snapshots[id(file)] = (file, file.snapshot())
        return file


def _load_player(loaded: Rsar, player: PlayerInfo) -> Player:
    return Player(
        loaded.name(player.string_id),
        playable_sound_count=player.playable_sound_count,
        heap_size=player.heap_size,
    )


def _take_tracks_from_sequences(archive: "SoundArchive") -> None:
    for sound in archive.sounds:
        if isinstance(sound, SequenceSound):
            tracks = tracks_from_sequence(sound)
            sound.track_flags = FIRST_TRACK if tracks is None else tracks


def _named_groups(loaded: Rsar) -> list[GroupInfo]:
    groups = loaded.groups
    if groups and groups[-1].string_id == NO_STRING:
        return groups[:-1]

    return groups


def _load_groups(loaded: Rsar, loader: _Loader, archive: "SoundArchive") -> list[LoadedGroup]:
    loaded_groups = []
    for info in _named_groups(loaded):
        group = Group(loaded.name(info.string_id))
        group.items = [
            loader.load_group_item(info, item, archive.files) for item in info.items
        ]
        stored = [
            (entry.file, entry.copy, wave_archive_of(entry)) for entry in group.items
        ]
        loaded_groups.append(LoadedGroup(group, stored))

    return loaded_groups


def _load_limits(limits: SoundArchivePlayerInfo) -> PlayerLimits:
    return PlayerLimits(
        sequence_sounds=limits.seq_sound_count,
        sequence_tracks=limits.seq_track_count,
        stream_sounds=limits.strm_sound_count,
        stream_tracks=limits.strm_track_count,
        stream_channels=limits.strm_channel_count,
        wave_sounds=limits.wave_sound_count,
        wave_tracks=limits.wave_track_count,
    )


def _loaded_hidden_group(loaded: Rsar, archive: "SoundArchive") -> list[tuple[SoundFile, WaveArchive | None]] | None:
    if len(_named_groups(loaded)) == len(loaded.groups):
        return None

    items = loaded.groups[-1].items
    files = [lookup(archive.files, item.file_id, "file") for item in items]
    if not same_objects(files, hidden_group(archive)):
        return None

    return [(file, file.wave_archive) for file in files]


def _read_trailer(archive: "SoundArchive", after_end: bytes) -> None:
    trailer = pysar_trailer.read(after_end)
    archive.provenance = provenance_of(archive, trailer)
    if trailer.status is pysar_trailer.Status.NONE:
        archive.trailer = after_end


def _load_sound(
    loaded: Rsar,
    info: SoundCommonInfo,
    archive: "SoundArchive",
    channel_masks: ChannelMasks,
) -> Sound:
    common: dict[str, Any] = {
        "name": loaded.name(info.string_id),
        "file": lookup(archive.files, info.file_id, "file"),
        "player": lookup(archive.players, info.player_id, "player"),
        "volume": info.volume,
        "player_priority": info.player_priority,
        "remote_filter": info.remote_filter,
        "pan_mode": info.pan_mode,
        "pan_curve": info.pan_curve,
        "actor_player_id": info.actor_player_id,
        "user_params": list(info.user_param),
        "sound_3d": _load_3d(info.param3d),
    }

    details = info.sound_info
    if isinstance(details, SeqSoundInfo):
        return SequenceSound(
            **common,
            start_offset=details.data_offset,
            banks=[lookup(archive.banks, details.bank_id, "bank")],
            track_flags=details.alloc_track,
            channel_priority=details.channel_priority,
            release_priority_fix=bool(details.release_priority_fix),
        )

    if isinstance(details, StrmSoundInfo):
        return _load_stream_sound(details, common, loaded.version, channel_masks)

    return WaveSound(
        **common,
        index=details.sub_no,
        track_count=details.alloc_track,
        channel_priority=details.channel_priority,
        release_priority_fix=bool(details.release_priority_fix),
    )


def _load_3d(param: Sound3DParam | None) -> Sound3D | None:
    if param is None:
        return None

    return Sound3D(
        flags=param.flags,
        decay_curve=param.decay_curve,
        decay_ratio=param.decay_ratio / WII_DECAY_RATIO_STEPS,
        doppler_factor=param.doppler_factor,
    )


def _load_stream_sound(
    details: StrmSoundInfo,
    common: dict[str, Any],
    version: Version,
    channel_masks: ChannelMasks,
) -> StreamSound:
    channel_count = details.alloc_channel_count
    mask = None
    if not STREAM_CHANNEL_COUNTS.available_in(version):
        mask = channel_count
        channel_count = mask.bit_count()

    sound = StreamSound(
        **common,
        channel_count=channel_count,
        track_flags=details.alloc_track_flag,
        start_position=details.start_position,
    )
    if mask is not None:
        channel_masks[id(sound)] = (sound, channel_count, mask)

    return sound
