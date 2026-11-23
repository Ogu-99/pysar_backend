"""Translate NintendoWare information records into editable archive items.

ItemLoader resolves file and item references after the shared file table is built. Unsupported optional fields are
rejected before saving can silently discard their values. A tolerant report drops references to missing items from
the lists of banks and sound sets and records what it dropped.
"""

from typing import TYPE_CHECKING, Any, TypeVar

from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.formats.nw import sar
from pysar_core.formats.nw.common import INVALID_ID, ItemType, unpack_bytes
from pysar_core.formats.nw.sar import (
    CTR_FRONT_BYPASS,
    OPTION_STRING_ID,
    PLAYER_OPTION_HEAP_SIZE,
    SEQUENCE_OPTION_PRIORITY,
    SEQUENCE_OPTION_START_OFFSET,
    SOUND_OPTION_3D,
    SOUND_OPTION_CTR,
    SOUND_OPTION_PAN,
    SOUND_OPTION_PLAYER,
    SOUND_OPTION_USER_PARAMS,
    STREAM_SOUND_OPTION_LOOP_END,
    STREAM_SOUND_OPTION_LOOP_START,
    STREAM_SOUND_OPTION_TYPE,
    WAVE_ARCHIVE_OPTION_WAVE_COUNT,
    WAVE_SOUND_OPTION_PRIORITY,
    WAVE_SOUND_OPTION_SENDS,
    BankInfo,
    PlayerInfo,
    SequenceSoundInfo,
    Sound3DInfo,
    SoundGroupInfo,
    SoundInfo,
    StreamSoundInfo,
    StreamTrackInfo,
    WaveSoundInfo,
)
from pysar_core.model.files import SoundFile, WaveArchive
from pysar_core.model.findings import Report
from pysar_core.model.items import (
    DEFAULT_PRIORITY,
    Bank,
    Player,
    SequenceSound,
    Sound,
    Sound3D,
    SoundSet,
    StreamFileType,
    StreamSound,
    StreamSoundTrack,
    WaveSound,
    called,
)
from pysar_core.model.loaders import lookup
from pysar_core.model.nw.common import index_of, is_wave_sound_set, item_of, optional_item_of
from pysar_core.platform import Platform

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

T = TypeVar("T")

SOUND_OPTIONS = {
    OPTION_STRING_ID,
    SOUND_OPTION_PAN,
    SOUND_OPTION_PLAYER,
    SOUND_OPTION_3D,
    SOUND_OPTION_CTR,
    *SOUND_OPTION_USER_PARAMS,
}
SEQUENCE_OPTIONS = {SEQUENCE_OPTION_START_OFFSET, SEQUENCE_OPTION_PRIORITY}
WAVE_SOUND_OPTIONS = {WAVE_SOUND_OPTION_PRIORITY, WAVE_SOUND_OPTION_SENDS}
STREAM_SOUND_OPTIONS = {STREAM_SOUND_OPTION_TYPE, STREAM_SOUND_OPTION_LOOP_START, STREAM_SOUND_OPTION_LOOP_END}
WAVE_ARCHIVE_OPTIONS = {OPTION_STRING_ID, WAVE_ARCHIVE_OPTION_WAVE_COUNT}
PLAYER_OPTIONS = {OPTION_STRING_ID, PLAYER_OPTION_HEAP_SIZE}
NAME_ONLY = {OPTION_STRING_ID}


class ItemLoader:
    """Resolve parsed records against the shared file table and already loaded archive items."""

    def __init__(self, loaded: sar.SoundArchive, files: list[SoundFile | WaveArchive | None], report: Report) -> None:
        self.loaded = loaded
        self.info = loaded.info

        self.files = files
        self.report = report

    def stored(self, file_id: int, kind: type[T], what: str) -> T:
        file = lookup(self.files, file_id, "file")
        if not isinstance(file, kind):
            raise FormatError(
                f"{what} refers to file {file_id!r} of type {type(file).__name__!r}, expected {kind.__name__!r}"
            )

        return file

    def player(self, info: PlayerInfo) -> Player:
        check_options(info.options, PLAYER_OPTIONS, "a player")
        return Player(
            self.loaded.name(info.options),
            playable_sound_count=info.playable_sound_count,
            heap_size=info.options.get(PLAYER_OPTION_HEAP_SIZE, 0),
        )

    def bank(self, info: BankInfo, archive: "SoundArchive") -> Bank:
        check_options(info.options, NAME_ONLY, "a bank")
        bank = Bank(self.loaded.name(info.options), self.stored(info.file_id, SoundFile, "bank"))
        bank.wave_archives = self.wave_archives(info.wave_archives.ids, archive, bank)
        return bank

    def wave_archives(self, ids: list[int], archive: "SoundArchive", owner: Bank | SoundSet) -> list[WaveArchive]:
        """Resolve a wave archive table. A tolerant report drops IDs of missing wave archives."""
        found = []
        errors: dict[int, FormatError] = {}
        for position, item_id in enumerate(ids):
            try:
                found.append(item_of(archive.wave_archives, item_id, ItemType.WAVE_ARCHIVE))
            except FormatError as error:
                errors[position] = error

        if errors:
            missing = ", ".join(f"0x{ids[position]:08X}" for position in errors)
            listed, left = (
                ("a wave archive ID", "It is") if len(errors) == 1 else (f"{len(errors)} wave archive IDs", "They are")
            )
            self.report.damage(
                next(iter(errors.values())),
                "dangling-wave-archive",
                f"{called(owner, start=True)} lists {listed} that no wave archive has: {missing}. {left} left out.",
                (owner,),
                ids=list(ids),
                dangling=list(errors),
            )

        return found

    def sound(self, info: SoundInfo, archive: "SoundArchive") -> Sound:
        options = info.options
        check_options(options, SOUND_OPTIONS, "a sound")
        pan_mode, pan_curve = _packed_pair(options.get(SOUND_OPTION_PAN, 0), "sound pan")
        player = options.get(SOUND_OPTION_PLAYER)
        player_priority, actor_player_id = DEFAULT_PRIORITY, 0
        if player is not None:
            player_priority, actor_player_id = _packed_pair(player, "sound player")

        ctr_flags = options.get(SOUND_OPTION_CTR, 0)
        if ctr_flags & ~CTR_FRONT_BYPASS:
            raise UnsupportedError(f"unsupported sound CTR flags {ctr_flags!r}")

        players = archive.players
        common: dict[str, Any] = {
            "name": self.loaded.name(options),
            "file": self.stored(info.file_id, SoundFile, "sound"),
            "player": optional_item_of(players, info.player_id, ItemType.PLAYER),
            "volume": info.volume,
            "remote_filter": info.remote_filter,
            "player_priority": player_priority,
            "pan_mode": pan_mode,
            "pan_curve": pan_curve,
            "actor_player_id": actor_player_id,
            "user_params": _user_params(options),
            "sound_3d": _sound_3d(info.sound_3d),
            "front_bypass": bool(ctr_flags & CTR_FRONT_BYPASS),
        }

        detail = info.detail
        if isinstance(detail, SequenceSoundInfo):
            return self.sequence_sound(detail, common, archive)

        if isinstance(detail, WaveSoundInfo):
            return self.wave_sound(detail, common)

        return self.stream_sound(detail, common)

    def stream_sound(self, info: StreamSoundInfo, common: dict[str, Any]) -> StreamSound:
        options = info.options
        check_options(options, STREAM_SOUND_OPTIONS, "a stream sound")
        sound = StreamSound(**common, channel_count=info.allocate_channel_count, track_flags=info.allocate_track_flags)
        version = self.loaded.version
        platform = self.loaded.platform
        if sar.STREAM_SOUND_TRACKS.available_in(version):
            sound.tracks = [_track(track, platform) for track in info.tracks.tracks]

        loop_options = {STREAM_SOUND_OPTION_LOOP_START, STREAM_SOUND_OPTION_LOOP_END} & options.keys()
        if loop_options and STREAM_SOUND_OPTION_TYPE not in options:
            raise UnsupportedError(
                f"stream {sound.name!r} has loop options {sorted(loop_options)!r} without a file-type option"
            )

        if STREAM_SOUND_OPTION_TYPE in options:
            start = options.get(STREAM_SOUND_OPTION_LOOP_START)
            end = options.get(STREAM_SOUND_OPTION_LOOP_END)
            _apply_type_info(sound, options[STREAM_SOUND_OPTION_TYPE], start, end)

        if not sar.FULL_STREAM_SOUND_INFO.available_in(version):
            return sound

        extension = info.extension
        if extension is not None:
            start, end = extension.loop_start, extension.loop_end
            _apply_type_info(sound, extension.type_info, start, end)

        sound.pitch = info.pitch
        sound.main_send = info.sends.main_send
        sound.fx_sends = info.sends.fx_sends(platform)
        if info.prefetch_file_id != INVALID_ID:
            if not sar.PREFETCH_STREAMS.available_in(version):
                raise UnsupportedError(
                    f"prefetch file {info.prefetch_file_id!r} is ignored by archive version {str(version)!r}"
                )

            sound.prefetch = self.stored(info.prefetch_file_id, SoundFile, "sound")

        return sound

    def sequence_sound(self, info: SequenceSoundInfo, common: dict[str, Any], archive: "SoundArchive") -> SequenceSound:
        options = info.options
        check_options(options, SEQUENCE_OPTIONS, "a sequence sound")

        # Missing priority fields select the SDK priority with fixed release priority.
        priority = options.get(SEQUENCE_OPTION_PRIORITY)
        channel_priority, release_priority_fix = _priority(priority, fixed=True)
        sound = SequenceSound(
            **common,
            start_offset=options.get(SEQUENCE_OPTION_START_OFFSET, 0),
            track_flags=info.allocate_track_flags,
            channel_priority=channel_priority,
            release_priority_fix=release_priority_fix,
        )
        sound.banks = self.banks(info.banks.ids, archive, sound)
        return sound

    def banks(self, ids: list[int], archive: "SoundArchive", sound: SequenceSound) -> list[Bank | None]:
        """Resolve a sequence's bank slots. A tolerant report empties slots with IDs of missing banks."""
        banks: list[Bank | None] = []
        for position, item_id in enumerate(ids):
            try:
                banks.append(optional_item_of(archive.banks, item_id, ItemType.BANK))
            except FormatError as error:
                banks.append(None)
                self.report.damage(
                    error,
                    "dangling-bank",
                    f"{called(sound)} uses bank ID 0x{item_id:08X} in slot {position} but no bank has that ID. The "
                    "slot is left empty.",
                    (sound,),
                    ids=list(ids),
                    dangling=[position],
                )

        return banks

    def wave_sound(self, info: WaveSoundInfo, common: dict[str, Any]) -> WaveSound:
        options = info.options
        check_options(options, WAVE_SOUND_OPTIONS, "a wave sound")
        priority = options.get(WAVE_SOUND_OPTION_PRIORITY)
        channel_priority, release_priority_fix = _priority(priority, fixed=False)
        sound = WaveSound(
            **common,
            index=info.index,
            track_count=info.allocate_track_count,
            channel_priority=channel_priority,
            release_priority_fix=release_priority_fix,
        )
        if info.sends is not None:
            sound.archive_sends = list(info.sends)

        return sound

    def sound_set(self, info: SoundGroupInfo, archive: "SoundArchive") -> SoundSet:
        check_options(info.options, NAME_ONLY, "a sound set")
        sound_set = SoundSet(self.loaded.name(info.options))
        indices = range(0)
        if (info.start_id == INVALID_ID) != (info.end_id == INVALID_ID):
            raise FormatError(
                f"sound set {sound_set.name!r} has an incomplete range {info.start_id!r}..{info.end_id!r}"
            )

        if info.start_id != INVALID_ID:
            first = index_of(archive.sounds, info.start_id, ItemType.SOUND)
            last = index_of(archive.sounds, info.end_id, ItemType.SOUND)
            if first > last:
                raise FormatError(
                    f"sound set {sound_set.name!r} starts at sound {first!r} after its last sound {last!r}"
                )

            indices = range(first, last + 1)
            sound_set.sounds = archive.sounds[first : last + 1]
        elif info.wave_sounds is not None and len(info.files.ids) == 1:
            file_id = info.files.ids[0]
            sound_set.file = self.stored(file_id, SoundFile, "sound set")

        wave_sounds = info.wave_sounds
        if wave_sounds is not None:
            check_options(wave_sounds.options, set(), "a set of wave sounds")
            sound_set.wave_archives = self.wave_archives(wave_sounds.wave_archives.ids, archive, sound_set)

        # Saving derives these tables from the sounds and would discard inconsistent source values.
        sounds = self.info.sounds.items
        files = dict.fromkeys(sounds[index].file_id for index in indices)
        if sound_set.file is not None:
            files = dict.fromkeys(info.files.ids)

        same_files = list(files) == info.files.ids
        same_kind = is_wave_sound_set(sound_set) == (wave_sounds is not None)
        if not same_files or not same_kind:
            raise UnsupportedError(
                f"sound set {sound_set.name!r} has file IDs {info.files.ids!r} or a kind inconsistent with its sounds"
            )

        return sound_set


def check_options(options: dict[int, int], known: set[int], what: str) -> None:
    """Reject optional values absent from the model's supported field set."""
    unknown = sorted(set(options) - known)
    if unknown:
        raise UnsupportedError(f"unsupported optional value {unknown[0]!r} in {what}: {options[unknown[0]]!r}")


def _track(info: StreamTrackInfo, platform: Platform) -> StreamSoundTrack:
    return StreamSoundTrack(
        channels=list(info.channels.indices),
        volume=info.volume,
        pan=info.pan,
        surround_pan=info.span,
        surround_mode=info.surround_mode,
        main_send=info.sends.main_send,
        fx_sends=info.sends.fx_sends(platform),
        lpf_freq=info.lpf_freq,
        biquad_type=info.biquad_type,
        biquad_value=info.biquad_value,
    )


def _packed_pair(value: int, context: str) -> tuple[int, int]:
    first, second, *unused = unpack_bytes(value)
    if any(unused):
        raise UnsupportedError(f"unsupported {context} value {value!r}")

    return first, second


def _priority(value: int | None, *, fixed: bool) -> tuple[int, bool]:
    if value is None:
        return DEFAULT_PRIORITY, fixed

    priority, fix = _packed_pair(value, "channel priority")
    if fix not in (0, 1):
        raise UnsupportedError(f"unsupported release-priority flag {fix!r}")

    return priority, bool(fix)


def _user_params(options: dict[int, int]) -> list[int]:
    params = []
    for bit in SOUND_OPTION_USER_PARAMS:
        if bit not in options:
            break

        params.append(options[bit])

    stored = sum(bit in options for bit in SOUND_OPTION_USER_PARAMS)
    if stored != len(params):
        raise UnsupportedError(
            f"sound user parameters have gaps at option bits "
            f"{[bit for bit in SOUND_OPTION_USER_PARAMS if bit in options]!r}"
        )

    return params


def _sound_3d(info: Sound3DInfo | None) -> Sound3D | None:
    if info is None:
        return None

    check_options(info.options, set(), "3D sound info")
    return Sound3D(
        flags=info.flags, decay_curve=info.decay_curve, decay_ratio=info.decay_ratio, doppler_factor=info.doppler_factor
    )


def _apply_type_info(sound: StreamSound, type_info: int, start: int | None, end: int | None) -> None:
    file_type, loops, decode_mode, unused = unpack_bytes(type_info)
    if file_type == StreamFileType.OPUS and loops <= 1 and not unused:
        _apply_opus_info(sound, bool(loops), decode_mode, start, end)
        return

    if file_type != StreamFileType.AAC or loops > 1 or decode_mode or unused:
        raise UnsupportedError(f"unsupported stream type info {type_info!r}")

    sound.file_type = StreamFileType.AAC
    if not loops:
        if start or end:
            raise UnsupportedError(f"non-looping stream stores loop bounds {start!r}..{end!r}")

        return

    if start is None or end is None:
        raise UnsupportedError(f"looping stream has incomplete loop bounds {start!r}..{end!r}")

    sound.loop = (start, end)


def _apply_opus_info(sound: StreamSound, loops: bool, decode_mode: int, start: int | None, end: int | None) -> None:
    # nn::atk plays an Opus file up to the loop end the archive gives, whether the sound loops or not
    if start is None or end is None:
        raise UnsupportedError(f"Opus stream {sound.name!r} has incomplete bounds {start!r}..{end!r}")

    sound.file_type = StreamFileType.OPUS
    sound.end = end
    sound.decode_mode = decode_mode
    if loops:
        sound.loop = (start, end)
    elif start:
        raise UnsupportedError(f"Opus stream {sound.name!r} doesn't loop but stores loop start {start!r}")
