"""Resolve RSAR tables into editable Wii archive items.

load() restores shared files and group overrides before retaining their original layout. Beta sequence allocation
and older stream channel masks are translated into the common model settings.

A tolerant load reads past a cut-off FILE block, damaged names, lost files and references to items that don't exist.
It keeps what is intact and records a finding for each loss.
"""

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, TypeVar

from pysar_core.binary import BinaryReader, Buffer, view_of
from pysar_core.binary.structs import size_of
from pysar_core.errors import FormatError, PysarCoreError, UnsupportedError, error_code, reading
from pysar_core.formats import pysar_trailer
from pysar_core.formats.nw4r import rsar
from pysar_core.formats.nw4r.file_layout import BLOCK_HEADER_SIZE, FILE_HEADER_SIZE, BlockLocation, FileHeader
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
from pysar_core.model.findings import Report, explain, record_findings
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
    called,
)
from pysar_core.model.loaders import loaded_target, lookup
from pysar_core.model.nw4r.file_block import Location, item_lists, same_objects, wave_archive_of
from pysar_core.model.nw4r.layout import ChannelMasks, LoadedGroup, Source, hidden_group, sources
from pysar_core.model.nw4r.sequences import starts_on_alloctrack, tracks_from_sequence
from pysar_core.model.nw4r.trailer import provenance_of
from pysar_core.model.nw4r.versions import file_versions
from pysar_core.model.nw4r.wave_files import waves_for
from pysar_core.sequence.commands import FIRST_TRACK
from pysar_core.versions import Version

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

StoredT = TypeVar("StoredT", bound=StoredFile)
T = TypeVar("T")

# A tolerant load pads a cut-off archive to its declared size so its tables read. It doesn't pad sizes that are far
# larger than the data, since those are more likely damage than a cut.
MAX_PADDED_SIZE = 1 << 30
MAX_PADDING_FACTOR = 8
FILE_BLOCK_ENTRY = FILE_HEADER_SIZE + 2 * size_of(BlockLocation)
# The file size follows the signature, the byte order mark and the version.
SIZE_OFFSET = 8


def load(archive: "SoundArchive", data: Buffer, *, tolerant: bool = False) -> None:
    """Populate a new archive from RSAR bytes.

    Contiguous typed buffers are borrowed as byte views. Their contents must remain unchanged while the archive is open.

    Args:
        tolerant: Read past damage to names, files and item references. Each loss becomes a finding.
    """
    data = view_of(data).cast("B")
    report = Report(tolerant=tolerant)
    size = len(data)
    if tolerant:
        data = _padded(data)

    loaded = rsar.read(data, tolerant=tolerant)
    header = FileHeader.read(BinaryReader(data), rsar.MAGIC, rsar.VERSIONS)
    for group_id, group_info in enumerate(loaded.groups):
        if group_info.ext_file_path is not None:
            raise UnsupportedError(f"external Wii group {group_id} is unsupported: {group_info.ext_file_path!r}")

    if loaded.unread_names is not None:
        report.damage(
            loaded.unread_names,
            "names-unreadable",
            f"{explain(loaded.unread_names, 'The table of names')} The items have no names.",
            detail=str(loaded.unread_names),
        )

    if size < len(data):
        report.note("archive-truncated", f"The archive ends {len(data) - size} bytes before the size its header gives.")

    _note_unread_entries(report, loaded)
    resolver = _Resolver(loaded, report)
    resolver.players = [
        None if player is None else _load_player(resolver, player)
        for player in resolver.present("players", loaded.players)
    ]
    archive.players = _present(resolver.players)
    file_body = BlockLocation.read(BinaryReader(data), FILE_BLOCK_ENTRY).offset + BLOCK_HEADER_SIZE
    loader = _Loader(loaded, view_of(loaded.file_data), report, readable=size - file_body)
    resolver.files = [
        None if info is None else loader.load_file(file_id, info)
        for file_id, info in enumerate(resolver.present("files", loaded.files))
    ]
    archive.files = _present(resolver.files)
    for bank_info in resolver.present("banks", loaded.banks):
        bank = None
        if bank_info is not None:
            bank = Bank(resolver.name(bank_info.string_id), None)
            bank.file = resolver.item(resolver.files, bank_info.file_id, "file", bank)

        resolver.banks.append(bank)

    archive.banks = _present(resolver.banks)
    channel_masks: ChannelMasks = {}
    sounds = resolver.present("sounds", loaded.sounds)
    archive.sounds = []
    for number, sound_info in enumerate(sounds):
        if sound_info is not None:
            with reading(f"sound {number}"):
                archive.sounds.append(_load_sound(resolver, sound_info, channel_masks))
    if starts_on_alloctrack(loaded.version):
        _take_tracks_from_sequences(archive)

    loaded_groups = _load_groups(resolver, loader)
    archive.groups = [loaded_group.group for loaded_group in loaded_groups]

    # Embedded overrides can introduce waves that no primary file references.
    archive.wave_archives = list(loader.wave_archives.values())

    # Beta readers allocate pools independently of the archive.
    if rsar.PLAYER_LIMITS.available_in(loaded.version):
        archive.limits = _load_limits(loaded.player_info)

    sources[archive] = Source(
        rsar=loaded,
        groups=loaded_groups,
        hidden=None if loaded.missing else _loaded_hidden_group(loaded, archive),
        item_lists=item_lists(archive),
        snapshots=loader.snapshots,
        channel_masks=channel_masks,
    )
    readable = file_versions(loaded.version)
    archive.target = loaded_target(archive, loaded.version, readable)
    _read_trailer(archive, bytes(data[header.file_size :]))
    record_findings(archive, report.findings)


def _padded(data: memoryview) -> memoryview:
    """Pad a cut-off archive with zeros up to the size its header declares."""
    try:
        declared = BinaryReader(data).u32_at(SIZE_OFFSET)
    except PysarCoreError:
        return data

    if not len(data) < declared <= min(MAX_PADDED_SIZE, len(data) * MAX_PADDING_FACTOR):
        return data

    return memoryview(bytes(data) + bytes(declared - len(data)))


def _note_unread_entries(report: Report, loaded: Rsar) -> None:
    for error in loaded.unread_entries:
        if error_code(error) == "bad-count":
            report.damage(
                error,
                "table-count",
                f"{explain(error, 'A table of the archive')} The entries that don't fit are left out.",
                detail=str(error),
            )

    for table, numbers in loaded.missing.items():
        noun = table.removesuffix("s")
        first = min(numbers)
        if len(numbers) == 1:
            message = f"{noun.capitalize()} {first} can't be read from the archive's tables. It is left out."
        else:
            message = f"{len(numbers)} {table} can't be read from the archive's tables. They are left out."

        report.damage(
            FormatError(f"{noun} {first} of the INFO block can't be read", code="bad-offset"),
            "entry-unreadable",
            message,
            table=table,
            numbers=sorted(numbers),
        )


class _Resolver:
    """Resolve names and numbered references. A tolerant report leaves references to missing items empty.

    The tables list the loaded items by their number. Entries that a tolerant load couldn't read are None.
    """

    def __init__(self, loaded: Rsar, report: Report) -> None:
        self.loaded = loaded
        self.report = report
        self.players: list[Player | None] = []
        self.files: list[SoundFile | None] = []
        self.banks: list[Bank | None] = []

    def present(self, table: str, entries: Sequence[T]) -> list[T | None]:
        """Return the entries of an INFO table with None for those a tolerant read couldn't read."""
        missing = self.loaded.missing.get(table, set())
        return [None if number in missing else entry for number, entry in enumerate(entries)]

    def name(self, string_id: int) -> str | None:
        try:
            return self.loaded.name(string_id)
        except FormatError as error:
            self.report.damage(
                error,
                "dangling-name",
                f"An item uses name {string_id} but the table of names doesn't have it. It has no name now.",
            )
            return None

    def item(self, items: list[T | None], index: int, what: str, owner: object) -> T | None:
        try:
            found = lookup(items, index, what)
            if found is None:
                raise FormatError(f"{what} {index} can't be read", code="bad-reference")

            return found
        except FormatError as error:
            kind = {"bank": "dangling-bank", "player": "dangling-player"}.get(what, "dangling-file")
            self.report.damage(
                error,
                kind,
                f"{called(owner, start=True)} uses {what} {index} but the archive has no {what} {index}. It has "
                f"no {what} now.",
                (owner,),
                ids=[index],
                dangling=[0],
            )
            return None


class _Loader:
    def __init__(self, loaded: Rsar, file_data: memoryview, report: Report, *, readable: int) -> None:
        self.loaded = loaded
        self.file_data = file_data
        self.report = report
        # Bytes of the FILE body the archive still holds. A cut-off archive was padded beyond them.
        self.readable = min(readable, len(file_data))
        self.wave_archives: dict[Location, WaveArchive] = {}
        self.snapshots: dict[int, tuple[StoredFile, object]] = {}
        # Shared spans avoid comparing large file payloads when resolving overrides.
        self.locations: dict[int, Location] = {}
        self.same_wave_archive = self._link_wave_locations()

    def load_file(self, file_id: int, info: FileInfo) -> SoundFile:
        if info.ext_file_path is not None:
            return SoundFile(external_path=info.ext_file_path, external_size=info.file_size)

        if not info.file_pos_table:
            if info.file_size:
                raise UnsupportedError(f"file {file_id} declares {info.file_size} bytes but has no group position")

            return self._remember(SoundFile(self.file_data[0:0]))

        # The first stored position defines the file outside a specific group.
        try:
            group, item = self._first_position(file_id, info.file_pos_table)
            data = self._data(group, item)
        except PysarCoreError as error:
            file = self._remember(SoundFile(self.file_data[0:0]))
            self.report.damage(
                error,
                "file-outside-archive",
                f"File {file_id} has no readable place in the archive. Its data is lost.",
                (file,),
                file_id=file_id,
            )
            return file

        file = SoundFile(data, wave_archive=self._wave_archive(group, item, file_id))
        self.locations[id(file)] = Location(group.offset + item.offset, item.size)
        return self._remember(file)

    def load_group_item(self, group: GroupInfo, item: GroupItemInfo, files: list[SoundFile | None]) -> GroupItem:
        file = lookup(files, item.file_id, "file")
        if file is None:
            raise FormatError(f"file {item.file_id} can't be read", code="bad-reference")
        data = self._data(group, item)
        wave_archive = self._wave_archive(group, item, item.file_id)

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
                f"file {file_id!r} points to group {position.group_id!r} item {position.index!r} "
                f"belonging to file {item.file_id!r}"
            )

        return group, item

    def _link_wave_locations(self) -> dict[Location, Location]:
        # Equal wave copies of one file must share edits. Unrelated files remain independent.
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

            try:
                own = self._wave_location(*self._first_position(file_id, info.file_pos_table))
            except FormatError:
                # load_file() reports the file. Its waves can't link to other copies.
                if not self.report.tolerant:
                    raise

                continue

            if own is None:
                continue

            for group, item in places.get(file_id, []):
                location = self._wave_location(group, item)
                if location is None or first(location) == first(own):
                    continue

                # Cache span comparisons because multiple files can share large wave archives.
                key = (own, location)
                if key not in compared:
                    same = own.size == location.size and self._readable(own) and self._readable(location)
                    if same:
                        # Byte equality uses memcmp instead of element-wise memoryview comparison.
                        same = bytes(self._slice(own)) == bytes(self._slice(location))

                    compared[key] = same

                if compared[key]:
                    links[first(location)] = first(own)

        return {location: first(location) for location in links}

    def _data(self, group: GroupInfo, item: GroupItemInfo) -> memoryview:
        if not item.size:
            return self.file_data[0:0]

        # Table offsets include the FILE header omitted by file_data.
        offset = group.offset + item.offset - BLOCK_HEADER_SIZE
        return self._slice(Location(offset, item.size))

    def _wave_archive(self, group: GroupInfo, item: GroupItemInfo, file_id: int) -> WaveArchive | None:
        location = self._wave_location(group, item)
        if location is None:
            return None

        location = self.same_wave_archive.get(location, location)
        wave_archive = self.wave_archives.get(location)
        if wave_archive is None:
            try:
                waves = self._slice(location)
            except FormatError as error:
                waves = self.file_data[0:0]
                self.report.damage(
                    error,
                    "file-outside-archive",
                    f"The wave data of file {file_id} lies outside the archive. It is lost.",
                    file_id=file_id,
                )

            wave_archive = self._remember(waves_for(self._data(group, item), waves))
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
                f"group data span ({offset}, {size}) is outside the FILE body of {len(self.file_data)} bytes",
                code="bad-offset",
            )

        if offset + size > self.readable:
            raise FormatError(
                f"group data span ({offset}, {size}) is past the end of the cut-off FILE body", code="truncated"
            )

        return self.file_data[offset : offset + size]

    def _readable(self, location: Location) -> bool:
        offset, size = location
        return offset >= 0 and offset + size <= self.readable

    def _remember(self, file: StoredT) -> StoredT:
        self.snapshots[id(file)] = (file, file.snapshot())
        return file


def _load_player(resolver: _Resolver, player: PlayerInfo) -> Player:
    return Player(
        resolver.name(player.string_id), playable_sound_count=player.playable_sound_count, heap_size=player.heap_size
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


def _load_groups(resolver: _Resolver, loader: _Loader) -> list[LoadedGroup]:
    loaded_groups = []
    named = _named_groups(resolver.loaded)
    for info in resolver.present("groups", named):
        if info is None:
            continue

        group = Group(resolver.name(info.string_id))
        for number, item in enumerate(info.items):
            try:
                group.items.append(loader.load_group_item(info, item, resolver.files))
            except FormatError as error:
                resolver.report.damage(
                    error,
                    "group-item-unreadable",
                    f"Item {number} of {called(group)} can't be read. The group leaves it out.",
                    (group,),
                )

        stored = [(entry.file, entry.copy, wave_archive_of(entry)) for entry in group.items]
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
    if any(not 0 <= item.file_id < len(archive.files) for item in items):
        return None

    files = [archive.files[item.file_id] for item in items]
    if not same_objects(files, hidden_group(archive)):
        return None

    return [(file, file.wave_archive) for file in files]


def _read_trailer(archive: "SoundArchive", after_end: bytes) -> None:
    trailer = pysar_trailer.read(after_end)
    archive.provenance = provenance_of(archive, trailer)
    if trailer.status is pysar_trailer.Status.NONE:
        archive.trailer = after_end


def _load_sound(resolver: _Resolver, info: SoundCommonInfo, channel_masks: ChannelMasks) -> Sound:
    loaded = resolver.loaded
    common: dict[str, Any] = {
        "name": resolver.name(info.string_id),
        "file": None,
        "player": None,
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
    sound: Sound
    if isinstance(details, SeqSoundInfo):
        sound = SequenceSound(
            **common,
            start_offset=details.data_offset,
            banks=[None],
            track_flags=details.alloc_track,
            channel_priority=details.channel_priority,
            release_priority_fix=bool(details.release_priority_fix),
        )
        sound.banks = [resolver.item(resolver.banks, details.bank_id, "bank", sound)]
    elif isinstance(details, StrmSoundInfo):
        sound = _load_stream_sound(details, common, loaded.version, channel_masks)
    else:
        sound = WaveSound(
            **common,
            index=details.sub_no,
            track_count=details.alloc_track,
            channel_priority=details.channel_priority,
            release_priority_fix=bool(details.release_priority_fix),
        )

    sound.file = resolver.item(resolver.files, info.file_id, "file", sound)
    sound.player = resolver.item(resolver.players, info.player_id, "player", sound)
    return sound


def _present(items: list[T | None]) -> list[T]:
    return [item for item in items if item is not None]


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
    details: StrmSoundInfo, common: dict[str, Any], version: Version, channel_masks: ChannelMasks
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
