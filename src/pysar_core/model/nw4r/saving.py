"""Serialize editable Wii archive items as RSAR tables.

save_parts() resolves item identities to table indices and writes group storage spans. Original FILE data can be
reused without joining it into one buffer. Trailer handling preserves valid provenance and discards unsafe opaque data.
"""

from typing import TYPE_CHECKING

from pysar_core.binary import Parts
from pysar_core.errors import UnsupportedError, WriteError
from pysar_core.formats import pysar_trailer
from pysar_core.formats.nw4r import rsar
from pysar_core.formats.nw4r.rsar import (
    NO_STRING,
    STREAM_CHANNEL_COUNTS,
    ArchiveLayout,
    BankInfo,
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
    SoundInfo,
    StrmSoundInfo,
    WaveSoundInfo,
)
from pysar_core.model.capabilities import CAPABILITIES, WII_DECAY_RATIO_STEPS
from pysar_core.model.files import Serialized, SoundFile
from pysar_core.model.items import (
    Bank,
    Group,
    GroupFile,
    GroupItem,
    Player,
    PlayerLimits,
    SequenceSound,
    Sound,
    Sound3D,
    StreamSound,
    WaveSound,
    describe,
)
from pysar_core.model.nw4r.file_block import BlockData, GroupLayout, build_layout, reuse_layout, unchanged_since_loading
from pysar_core.model.nw4r.layout import ChannelMasks, Source, hidden_group, sources
from pysar_core.model.nw4r.trailer import marks_of
from pysar_core.platform import Family
from pysar_core.versions import Version

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

USER_PARAM_COUNT = CAPABILITIES[Family.NW4R].user_params

# Games ignore these counts and retail files conventionally store -1.
ENTRY_NUM = -1


class _Ids:
    def __init__(self, archive: "SoundArchive") -> None:
        self.players = {id(player): index for index, player in enumerate(archive.players)}
        self.banks = {id(bank): index for index, bank in enumerate(archive.banks)}
        self.files = {id(file): index for index, file in enumerate(archive.files)}

    def player(self, player: Player | None, owner: object) -> int:
        return _find_id(self.players, player, "player", owner)

    def bank(self, bank: Bank, owner: object) -> int:
        return _find_id(self.banks, bank, "bank", owner)

    def file(self, file: GroupFile | None, owner: object) -> int:
        return _find_id(self.files, file, "file", owner)


def _find_id(ids: dict[int, int], item: object, what: str, owner: object) -> int:
    if item is None:
        raise WriteError(f"missing {what} for {describe(owner)}")

    index = ids.get(id(item))
    if index is None:
        raise WriteError(f"{what} {describe(item)} referenced by {describe(owner)} is not in the archive")

    return index


class _Strings:
    def __init__(self) -> None:
        self.strings: list[str] = []

    def add(self, name: str | None) -> int:
        if name is None:
            return NO_STRING

        self.strings.append(name)
        return len(self.strings) - 1


def save_parts(archive: "SoundArchive", *, reuse_file_block: bool = True) -> Parts:
    """Serialize the root archive and its provenance trailer.

    Args:
        reuse_file_block: Retain loaded FILE spans when unchanged. False also discards opaque trailers.
    """
    archive.check_storable()
    hidden = hidden_group(archive)
    groups = _stored_groups(archive, hidden)
    source = sources.get(archive)
    serialized = Serialized()
    reused = source if reuse_file_block else None
    file_data, group_layouts = _file_block(archive, groups, hidden, reused, serialized)

    ids = _Ids(archive)
    strings = _Strings()
    add = strings.add
    players = [_save_player(player, add(player.name)) for player in archive.players]
    group_names = [*(add(group.name) for group in archive.groups), NO_STRING]
    banks = [_save_bank(bank, add(bank.name), ids) for bank in archive.banks]
    channel_masks = source.channel_masks if source is not None else {}
    sounds = [_save_sound(archive, sound, add(sound.name), ids, channel_masks) for sound in archive.sounds]

    positions = _file_positions(groups, group_layouts)
    files = [_save_file(file, positions.get(id(file), []), serialized) for file in archive.files]
    stored = zip(groups, group_names, group_layouts, strict=True)
    group_infos = [_save_group(group, string_id, group_layout, ids) for group, string_id, group_layout in stored]
    result = Rsar(
        version=archive.version,
        strings=strings.strings,
        sounds=sounds,
        banks=banks,
        players=players,
        files=files,
        groups=group_infos,
        player_info=_save_limits(archive.limits),
        file_data=file_data,
        layout=source.rsar.layout if source is not None else ArchiveLayout(),
    )
    trailer = _trailer(archive, reused, serialized)
    return Parts([*rsar.write_parts(result).parts, trailer])


def _stored_groups(archive: "SoundArchive", hidden: list[SoundFile]) -> list[Group]:
    groups = [*archive.groups, Group(None, [GroupItem(file) for file in hidden])]
    for group in groups:
        if group.external_path is not None:
            raise UnsupportedError(f"external Wii group {group.name!r} is unsupported: {group.external_path!r}")

    return groups


def _file_block(
    archive: "SoundArchive", groups: list[Group], hidden: list[SoundFile], source: Source | None, serialized: Serialized
) -> tuple[BlockData, list[GroupLayout]]:
    layout = None
    if source is not None:
        layout = reuse_layout(archive, source, hidden, serialized)

    if layout is None:
        layout = build_layout(groups, serialized)

    return layout


def _save_player(player: Player, string_id: int) -> PlayerInfo:
    return PlayerInfo(string_id=string_id, playable_sound_count=player.playable_sound_count, heap_size=player.heap_size)


def _save_bank(bank: Bank, string_id: int, ids: _Ids) -> BankInfo:
    return BankInfo(string_id=string_id, file_id=ids.file(bank.file, bank))


def _save_limits(limits: PlayerLimits) -> SoundArchivePlayerInfo:
    return SoundArchivePlayerInfo(
        seq_sound_count=limits.sequence_sounds,
        seq_track_count=limits.sequence_tracks,
        strm_sound_count=limits.stream_sounds,
        strm_track_count=limits.stream_tracks,
        strm_channel_count=limits.stream_channels,
        wave_sound_count=limits.wave_sounds,
        wave_track_count=limits.wave_tracks,
    )


def _trailer(archive: "SoundArchive", source: Source | None, serialized: Serialized) -> bytes:
    # Opaque trailers may contain offsets or IDs invalidated by a rebuilt layout.
    trailer = pysar_trailer.write(marks_of(archive))
    if not trailer and archive.trailer and source is not None:
        unchanged = unchanged_since_loading(archive, source, serialized)
        trailer = archive.trailer if unchanged else b""

    return trailer


def _save_sound(
    archive: "SoundArchive", sound: Sound, string_id: int, ids: _Ids, channel_masks: ChannelMasks
) -> SoundCommonInfo:
    count = len(sound.user_params)
    if count > USER_PARAM_COUNT:
        raise WriteError(
            f"too many user parameters for {describe(sound)}: got {count}, Wii archives store {USER_PARAM_COUNT}"
        )

    user_params = [*sound.user_params, *[0] * (USER_PARAM_COUNT - count)]

    return SoundCommonInfo(
        string_id=string_id,
        file_id=ids.file(sound.file, sound),
        player_id=ids.player(sound.player, sound),
        param3d=_save_3d(sound.sound_3d, archive.version),
        volume=sound.volume,
        player_priority=sound.player_priority,
        remote_filter=sound.remote_filter,
        sound_info=_save_details(archive, sound, ids, channel_masks),
        user_param=tuple(user_params),
        pan_mode=sound.pan_mode,
        pan_curve=sound.pan_curve,
        actor_player_id=sound.actor_player_id,
    )


def _save_3d(sound_3d: Sound3D | None, version: Version) -> Sound3DParam | None:
    stored = rsar.SOUND_3D_PARAMS.available_in(version)
    # Beta layouts require a 3D record even when the sound uses default settings.
    if sound_3d is None and stored and not rsar.SDK_LAYOUT.available_in(version):
        sound_3d = Sound3D()

    if sound_3d is None or (sound_3d == Sound3D() and not stored):
        return None

    return Sound3DParam(
        flags=sound_3d.flags,
        decay_curve=sound_3d.decay_curve,
        decay_ratio=round(sound_3d.decay_ratio * WII_DECAY_RATIO_STEPS),
        doppler_factor=sound_3d.doppler_factor,
    )


def _save_details(archive: "SoundArchive", sound: Sound, ids: _Ids, channel_masks: ChannelMasks) -> SoundInfo:
    if isinstance(sound, SequenceSound):
        banks = sound.banks
        if len(banks) != 1 or banks[0] is None:
            raise WriteError(f"expected one bank for Wii sequence {sound.name!r}, got {banks!r}")

        return SeqSoundInfo(
            data_offset=sound.start_offset,
            bank_id=ids.bank(banks[0], sound),
            alloc_track=sound.track_flags,
            channel_priority=sound.channel_priority,
            release_priority_fix=int(sound.release_priority_fix),
        )

    if isinstance(sound, StreamSound):
        channels = sound.channel_count
        if not STREAM_CHANNEL_COUNTS.available_in(archive.version):
            channels = _channel_mask(sound, channel_masks)

        return StrmSoundInfo(
            start_position=sound.start_position, alloc_channel_count=channels, alloc_track_flag=sound.track_flags
        )

    if isinstance(sound, WaveSound):
        return WaveSoundInfo(
            sub_no=sound.index,
            alloc_track=sound.track_count,
            channel_priority=sound.channel_priority,
            release_priority_fix=int(sound.release_priority_fix),
        )

    raise WriteError(f"unsupported Wii sound type {type(sound).__name__!r}")


def _channel_mask(sound: StreamSound, channel_masks: ChannelMasks) -> int:
    # A channel count alone cannot reproduce an original noncontiguous selection.
    loaded = channel_masks.get(id(sound))
    if loaded is not None:
        _, count, mask = loaded
        if count == sound.channel_count:
            return mask

    if not 0 <= sound.channel_count <= 16:
        raise WriteError(
            f"channel count {sound.channel_count!r} for {describe(sound)} cannot fit a 16-bit channel mask"
        )

    return (1 << sound.channel_count) - 1


def _save_file(file: SoundFile, positions: list[FilePos], serialized: Serialized) -> FileInfo:
    if file.is_external:
        return FileInfo(
            file_size=file.external_size, entry_num=ENTRY_NUM, ext_file_path=file.external_path, file_pos_table=[]
        )

    wave_archive = file.wave_archive
    wave_size = serialized.size(wave_archive) if wave_archive is not None else 0
    return FileInfo(
        file_size=serialized.size(file), wave_data_file_size=wave_size, entry_num=ENTRY_NUM, file_pos_table=positions
    )


def _save_group(group: Group, string_id: int, layout: GroupLayout, ids: _Ids) -> GroupInfo:
    items = [
        GroupItemInfo(file_id=ids.file(entry.file, group), **item._asdict())
        for entry, item in zip(group.items, layout.items, strict=True)
    ]
    return GroupInfo(
        string_id=string_id,
        entry_num=ENTRY_NUM,
        offset=layout.offset,
        size=layout.size,
        wave_data_offset=layout.wave_data_offset,
        wave_data_size=layout.wave_data_size,
        items=items,
    )


def _file_positions(groups: list[Group], layouts: list[GroupLayout]) -> dict[int, list[FilePos]]:
    primary: dict[int, list[FilePos]] = {}
    copies: dict[int, list[FilePos]] = {}
    for group_id, (group, layout) in enumerate(zip(groups, layouts, strict=True)):
        for index, (entry, item) in enumerate(zip(group.items, layout.items, strict=True)):
            # Empty retail placeholders have no stored file positions.
            if not item.size:
                continue

            positions = primary if entry.copy is None else copies
            position = FilePos(group_id=group_id, index=index)
            positions.setdefault(id(entry.file), []).append(position)

    # Primary data precedes overrides because the reader takes its file size from that entry.
    for file_id, entries in copies.items():
        primary.setdefault(file_id, []).extend(entries)

    return primary
