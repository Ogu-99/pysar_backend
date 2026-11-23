"""Save NintendoWare model objects as archive tables and file data.

save_parts() validates the target version and assigns IDs to model objects. FileBlock handles resource placement.
The returned parts retain file buffers until the caller writes them.
"""

from typing import TYPE_CHECKING

from pysar_core.binary import Parts
from pysar_core.errors import WriteError
from pysar_core.formats.nw import sar, war
from pysar_core.formats.nw.common import INVALID_ID, packed_value
from pysar_core.formats.nw.sar import (
    CTR_FRONT_BYPASS,
    OPTION_STRING_ID,
    PLAYER_OPTION_HEAP_SIZE,
    SEQUENCE_OPTION_PRIORITY,
    SEQUENCE_OPTION_START_OFFSET,
    SOUND_OPTION_CTR,
    SOUND_OPTION_PAN,
    SOUND_OPTION_PLAYER,
    SOUND_OPTION_USER_PARAMS,
    STREAM_SOUND_OPTION_LOOP_END,
    STREAM_SOUND_OPTION_LOOP_START,
    STREAM_SOUND_OPTION_TYPE,
    WAVE_ARCHIVE_OPTION_WAVE_COUNT,
    WAVE_SOUND_OPTION_PRIORITY,
    BankInfo,
    BankTable,
    ChannelIndexTable,
    FileInfo,
    FileTable,
    GroupInfo,
    GroupTable,
    IdTable,
    InfoBlock,
    PlayerInfo,
    PlayerTable,
    SendValue,
    SequenceSoundInfo,
    Sound3DInfo,
    SoundArchivePlayerInfo,
    SoundGroupInfo,
    SoundGroupTable,
    SoundInfo,
    SoundTable,
    StreamSoundExtension,
    StreamSoundInfo,
    StreamTrackInfo,
    StreamTrackTable,
    WaveArchiveInfo,
    WaveArchiveTable,
    WaveSoundGroupInfo,
    WaveSoundInfo,
)
from pysar_core.model.files import WaveArchive
from pysar_core.model.items import (
    Bank,
    Group,
    Player,
    PlayerLimits,
    SequenceSound,
    Sound,
    SoundSet,
    StreamFileType,
    StreamSound,
    StreamSoundTrack,
    WaveSound,
    describe,
)
from pysar_core.model.nw.common import Ids, is_wave_sound_set, unread_buffer_times
from pysar_core.model.nw.file_block import FileBlock
from pysar_core.model.nw.layout import Layout, layout_of
from pysar_core.model.nw.versions import stores, unstored_settings
from pysar_core.versions import Version

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


class _Strings:
    def __init__(self) -> None:
        self.strings: list[str] = []

    def add(self, name: str | None) -> int | None:
        if name is None:
            return None

        self.strings.append(name)
        return len(self.strings) - 1


def save_parts(archive: "SoundArchive", *, reuse_file_block: bool = True) -> Parts:
    """Serialize an archive without joining its resource buffers.

    The registry passes reuse_file_block to all family adapters. NintendoWare rebuilds the FILE layout for each save.
    Unrepresentable settings raise WriteError before output is returned.
    """
    archive.check_storable()
    unstored = next(unstored_settings(archive), None)
    if unstored is not None:
        item, reason = unstored
        raise WriteError(f"cannot save {describe(item)}: {reason}")

    ids = Ids(archive)
    layout = layout_of(archive)
    files, file_data, cut_size = FileBlock(archive, ids, layout).lay_out()
    strings = _Strings()
    result = sar.SoundArchive(
        strings=None if archive.names_left_out else strings.strings,
        info=_info_block(archive, ids, strings, files, layout),
        file_data=file_data,
        cut_file_block_size=cut_size,
        prefetch_room=layout.prefetch_room,
        platform=archive.platform,
        version=archive.version,
    )
    return Parts([*sar.write_parts(result).parts, archive.trailer])


def _info_block(
    archive: "SoundArchive", ids: Ids, strings: _Strings, files: list[FileInfo], layout: Layout
) -> InfoBlock:
    version = archive.version
    add = strings.add
    sounds = [_save_sound(sound, add(sound.name), ids, version) for sound in archive.sounds]
    sound_sets = [_save_sound_set(sound_set, add(sound_set.name), ids) for sound_set in archive.sound_sets]
    banks = [_save_bank(bank, add(bank.name), ids) for bank in archive.banks]
    wave_archives = [
        _save_wave_archive(archive, wave_archive, add(wave_archive.name), ids, layout)
        for wave_archive in archive.wave_archives
    ]
    groups = [GroupInfo(_group_file_id(group, ids), _name_option(add(group.name))) for group in archive.groups]
    players = [_save_player(player, add(player.name)) for player in archive.players]
    return InfoBlock(
        sounds=SoundTable(sounds),
        sound_groups=SoundGroupTable(sound_sets),
        banks=BankTable(banks),
        wave_archives=WaveArchiveTable(wave_archives),
        groups=GroupTable(groups),
        players=PlayerTable(players),
        files=FileTable(files),
        player_info=_save_limits(archive.limits, version, layout),
    )


def _save_bank(bank: Bank, string_id: int | None, ids: Ids) -> BankInfo:
    wave_archives = [ids.item(each, bank) for each in bank.wave_archives]
    return BankInfo(
        file_id=ids.file(bank.file, bank), wave_archives=IdTable(wave_archives), options=_name_option(string_id)
    )


def _save_player(player: Player, string_id: int | None) -> PlayerInfo:
    options = {**_name_option(string_id), PLAYER_OPTION_HEAP_SIZE: player.heap_size}
    return PlayerInfo(playable_sound_count=player.playable_sound_count, options=options)


def _group_file_id(group: Group, ids: Ids) -> int:
    if group.stored:
        return ids.file(group, group)

    if (group.items or group.loads) and group.external_path is None:
        raise WriteError(f"cannot save {describe(group)}: it isn't stored but has files or load items")

    return INVALID_ID


def _name_option(string_id: int | None) -> dict[int, int]:
    return {} if string_id is None else {OPTION_STRING_ID: string_id}


def _save_sound(sound: Sound, string_id: int | None, ids: Ids, version: Version) -> SoundInfo:
    if len(sound.user_params) > len(SOUND_OPTION_USER_PARAMS):
        count = len(SOUND_OPTION_USER_PARAMS)
        raise WriteError(
            f"cannot save {describe(sound)}: {len(sound.user_params)!r} user parameters exceed the limit of {count!r}"
        )

    options = {
        **_name_option(string_id),
        SOUND_OPTION_PAN: packed_value(sound.pan_mode, sound.pan_curve),
        SOUND_OPTION_PLAYER: packed_value(sound.player_priority, sound.actor_player_id),
        SOUND_OPTION_CTR: CTR_FRONT_BYPASS if sound.front_bypass else 0,
        **dict(zip(SOUND_OPTION_USER_PARAMS, sound.user_params, strict=False)),
    }
    if not stores(version, type(sound), "front_bypass"):
        if sound.front_bypass:
            raise WriteError(
                f"cannot save {describe(sound)}: archive version {str(version)!r} cannot store front bypass"
            )

        del options[SOUND_OPTION_CTR]

    sound_3d = None
    if sound.sound_3d is not None:
        sound_3d = Sound3DInfo(
            flags=sound.sound_3d.flags,
            decay_ratio=sound.sound_3d.decay_ratio,
            decay_curve=sound.sound_3d.decay_curve,
            doppler_factor=sound.sound_3d.doppler_factor,
        )

    return SoundInfo(
        file_id=ids.file(sound.file, sound),
        player_id=ids.optional_item(sound.player, sound),
        volume=sound.volume,
        remote_filter=sound.remote_filter,
        detail=_save_details(sound, ids, version),
        options=options,
        sound_3d=sound_3d,
    )


def _save_details(sound: Sound, ids: Ids, version: Version) -> SequenceSoundInfo | WaveSoundInfo | StreamSoundInfo:
    if isinstance(sound, SequenceSound):
        return SequenceSoundInfo(
            banks=IdTable([ids.optional_item(bank, sound) for bank in sound.banks]),
            allocate_track_flags=sound.track_flags,
            options={
                SEQUENCE_OPTION_START_OFFSET: sound.start_offset,
                SEQUENCE_OPTION_PRIORITY: _priority_value(sound),
            },
        )

    if isinstance(sound, WaveSound):
        sends = None
        if sar.WAVE_SOUND_SENDS.available_in(version):
            sends = list(sound.archive_sends)

        return WaveSoundInfo(
            index=sound.index,
            allocate_track_count=sound.track_count,
            options={WAVE_SOUND_OPTION_PRIORITY: _priority_value(sound)},
            sends=sends,
        )

    if isinstance(sound, StreamSound):
        return _save_stream(sound, ids, version)

    raise WriteError(f"cannot save unsupported sound type {type(sound).__name__!r}")


def _save_stream(sound: StreamSound, ids: Ids, version: Version) -> StreamSoundInfo:
    info = StreamSoundInfo(allocate_track_flags=sound.track_flags, allocate_channel_count=sound.channel_count)
    file_type, loops = sound.file_type, sound.loop is not None
    if file_type is StreamFileType.STREAM and loops:
        raise WriteError(f"cannot save {describe(sound)}: loop {sound.loop!r} belongs in its stream file")

    if sar.STREAM_SOUND_TRACKS.available_in(version):
        if sound.tracks is None:
            raise WriteError(f"cannot save {describe(sound)} without tracks in archive version {str(version)!r}")

        tracks = [_save_track(track) for track in sound.tracks]
        info.tracks = StreamTrackTable(tracks)

    # Native streams keep loops in their own headers. AAC and Opus files need archive metadata.
    start, end = sound.loop or (0, 0)
    type_info = packed_value(file_type, loops)
    if file_type is StreamFileType.OPUS:
        start, end, type_info = _opus_info(sound)

    if not sar.FULL_STREAM_SOUND_INFO.available_in(version):
        if file_type is not StreamFileType.STREAM:
            info.options[STREAM_SOUND_OPTION_TYPE] = type_info

        if loops:
            info.options[STREAM_SOUND_OPTION_LOOP_START] = start
            info.options[STREAM_SOUND_OPTION_LOOP_END] = end

        return info

    if file_type is not StreamFileType.STREAM:
        info.extension = StreamSoundExtension(type_info, start, end)

    info.pitch = sound.pitch
    info.sends = SendValue(sound.main_send, *sound.fx_sends)
    if sound.prefetch is not None:
        info.prefetch_file_id = ids.file(sound.prefetch, sound)

    return info


def _opus_info(sound: StreamSound) -> tuple[int, int, int]:
    """Return the start, end and type info of an Opus stream sound. The game plays its file up to end."""
    if sound.end is None:
        raise WriteError(f"cannot save {describe(sound)}: an Opus stream needs the end of its file")

    if sound.loop is not None and sound.loop[1] != sound.end:
        raise WriteError(f"cannot save {describe(sound)}: its loop {sound.loop!r} has to end at its end {sound.end!r}")

    start = sound.loop[0] if sound.loop is not None else 0
    return start, sound.end, packed_value(StreamFileType.OPUS, sound.loop is not None, sound.decode_mode)


def _save_track(track: StreamSoundTrack) -> StreamTrackInfo:
    return StreamTrackInfo(
        volume=track.volume,
        pan=track.pan,
        span=track.surround_pan,
        surround_mode=track.surround_mode,
        channels=ChannelIndexTable(list(track.channels)),
        sends=SendValue(track.main_send, *track.fx_sends),
        lpf_freq=track.lpf_freq,
        biquad_type=track.biquad_type,
        biquad_value=track.biquad_value,
    )


def _save_sound_set(sound_set: SoundSet, string_id: int | None, ids: Ids) -> SoundGroupInfo:
    info = SoundGroupInfo(options=_name_option(string_id))
    sounds = sound_set.sounds
    if sounds:
        first = ids.item(sounds[0], sound_set)
        sound_ids = [ids.item(sound, sound_set) for sound in sounds]
        if sound_ids != list(range(first, first + len(sounds))):
            raise WriteError(
                f"cannot save {describe(sound_set)}: sound IDs {sound_ids!r} don't follow each other in the archive"
            )

        info.start_id, info.end_id = sound_ids[0], sound_ids[-1]
        files = dict.fromkeys(ids.file(sound.file, sound) for sound in sounds)
        info.files = IdTable(list(files))
        if sound_set.file is not None:
            raise WriteError(f"cannot save {describe(sound_set)} with both sounds and a file")
    elif sound_set.file is not None:
        info.files = IdTable([ids.file(sound_set.file, sound_set)])

    wave_archives = [ids.item(each, sound_set) for each in sound_set.wave_archives]
    if is_wave_sound_set(sound_set):
        info.wave_sounds = WaveSoundGroupInfo(IdTable(wave_archives))
    elif wave_archives:
        raise WriteError(f"cannot save {describe(sound_set)} with wave archives because it is not a wave-sound set")

    return info


def _save_wave_archive(
    archive: "SoundArchive", wave_archive: WaveArchive, string_id: int | None, ids: Ids, layout: Layout
) -> WaveArchiveInfo:
    options = _name_option(string_id)

    # Individual loading needs a count before the wave archive is opened.
    if wave_archive.load_individually:
        options[WAVE_ARCHIVE_OPTION_WAVE_COUNT] = _wave_count(archive, wave_archive, layout)

    return WaveArchiveInfo(
        file_id=ids.file(wave_archive, wave_archive), load_individually=wave_archive.load_individually, options=options
    )


def _wave_count(archive: "SoundArchive", wave_archive: WaveArchive, layout: Layout) -> int:
    """Count waves without loading a wave archive that opened without data. Other external ones are loaded."""
    loaded = layout.wave_counts.get(wave_archive)
    if wave_archive.is_empty and loaded is not None:
        return loaded

    if not archive.hold_external_data(wave_archive):
        raise WriteError(f"cannot count the waves of {describe(wave_archive)} without its data")

    contents = wave_archive.peek_contents()
    if not isinstance(contents, war.WaveArchive):
        raise WriteError(
            f"cannot load waves individually from {describe(wave_archive)}: "
            f"expected a wave archive, got {type(contents).__name__!r}"
        )

    return len(contents.waves)


def _save_limits(limits: PlayerLimits, version: Version, layout: Layout) -> SoundArchivePlayerInfo:
    buffer_times = layout.unread_buffer_times
    if buffer_times is None:
        buffer_times = unread_buffer_times(version)

    if sar.STREAM_BUFFER_TIMES.available_in(version):
        buffer_times = limits.stream_buffer_times

    return SoundArchivePlayerInfo(
        sequence_sound_count=limits.sequence_sounds,
        sequence_track_count=limits.sequence_tracks,
        stream_sound_count=limits.stream_sounds,
        stream_track_count=limits.stream_tracks,
        stream_channel_count=limits.stream_channels,
        wave_sound_count=limits.wave_sounds,
        wave_track_count=limits.wave_tracks,
        stream_buffer_times=buffer_times,
        advanced_wave_sounds=layout.advanced_wave_sounds,
    )


def _priority_value(sound: SequenceSound | WaveSound) -> int:
    return packed_value(sound.channel_priority, int(sound.release_priority_fix))
