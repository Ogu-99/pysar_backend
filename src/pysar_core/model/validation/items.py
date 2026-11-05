"""Validate archive metadata and playback settings.

ItemChecks verifies names and references against the archive's target. Numeric limits follow the sound library's
accepted ranges. Shared checks in checker.py collect errors without changing the archive.
"""

import re
from collections.abc import Sequence

from pysar_core.formats import FileKind
from pysar_core.formats.nw4r.rseq import Rseq
from pysar_core.formats.nw4r.rwsd import Rwsd
from pysar_core.formats.support import platform_named, platform_support
from pysar_core.model.cleanup import find_unused
from pysar_core.model.families import archive_format
from pysar_core.model.files import SoundFile
from pysar_core.model.items import (
    DECAY_CURVE_LINEAR,
    DECAY_CURVE_LOG,
    PAN_CURVE_LINEAR_0DB_CLAMP,
    PAN_CURVE_SQRT,
    PAN_MODE_BALANCE,
    PAN_MODE_DUAL,
    Bank,
    Item,
    Player,
    PlayerLimits,
    SequenceSound,
    Sound,
    StreamSound,
    WaveSound,
    describe,
    kind_name,
)
from pysar_core.model.validation.checker import DATA_ERRORS, S32_MAX, U8_MAX, U16_MAX, U32_MAX, Checker, is_number
from pysar_core.platform import Family
from pysar_core.sequence.commands import FIRST_TRACK, TRACKS, Opcode

# Higher priorities trigger assertions in the Nintendo sound library.
MAX_PRIORITY = 127
MAX_REMOTE_FILTER = 127
ACTOR_PLAYER_COUNT = 4

# Nintendo tools restrict names to ASCII identifiers.
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

COUNTED_LIMITS = (
    "sequence_sounds",
    "sequence_tracks",
    "stream_sounds",
    "stream_tracks",
    "stream_channels",
    "wave_sounds",
    "wave_tracks",
)

SOUND_FILES = {SequenceSound: FileKind.SEQUENCE, StreamSound: FileKind.STREAM, WaveSound: FileKind.WAVE_SOUND}


class ItemChecks(Checker):
    def check_archive(self) -> None:
        archive = self.archive
        family, platform = archive.family, archive.platform
        support = platform_support(family, platform)
        if not support.archives:
            message = f"cannot save archives for {platform_named(family, platform)!r}"
            self.error(message, archive)
            return

        if self.capabilities.read_only:
            named = platform_named(family, platform)
            message = f"cannot save read-only {named!r} archives"
            self.warning(message, archive)

        for kind, version in archive.target.versions.items():
            versions = support.versions.get(kind)
            if versions is not None and version not in versions:
                magic = kind.magic(family)
                message = f"cannot save {magic!r} files of version {str(version)!r}"
                self.error(f"{message}, supported versions are {str(versions)!r}", archive)

        version = archive.version
        in_range = version in support.versions[FileKind.SOUND_ARCHIVE]
        if in_range and not archive_format(family, platform).supports(version):
            magic = FileKind.SOUND_ARCHIVE.magic(family)
            self.error(f"cannot save {magic!r} files of version {str(version)!r}", archive)

    def check_stored_settings(self) -> None:
        """Report unsupported settings and version-dependent omissions."""
        if not platform_support(self.archive.family, self.archive.platform).archives:
            return

        platform = self.archive.platform.value
        for item, name in self.archive.unstorable_settings():
            setting = name.replace("_", " ")
            self.error_about(item, f"uses unsupported setting {setting!r} for {platform!r}")

        module = archive_format(self.archive.family, self.archive.platform)
        try:
            unstored = list(module.unstored_settings(self.archive))
            dropped = list(module.dropped_settings(self.archive))
            ignored = list(module.ignored_settings(self.archive))
        except DATA_ERRORS as error:
            message = f"cannot check archive settings: {error}"
            self.error(message, self.archive)
            return

        for item, message in unstored:
            self.error_about(item, message)

        for item, message in [*dropped, *ignored]:
            self.warning_about(item, message)

    def check_names(self) -> None:
        archive = self.archive
        kinds: list[Sequence[Item]] = [
            archive.sounds,
            archive.sound_sets,
            archive.banks,
            archive.players,
            archive.groups,
        ]
        if self.capabilities.wave_archive_items:
            kinds.append(archive.wave_archives)

        if self.capabilities.shared_namespace:
            kinds = [[item for items in kinds for item in items]]

        for items in kinds:
            seen: dict[str, Item] = {}
            for item in items:
                name = getattr(item, "name", None)
                if name is None:
                    continue

                if not isinstance(name, str):
                    self.error_about(item, f"has a non-string name {name!r}")
                    continue

                self.check_name(item, name)
                if name in seen:
                    other = kind_name(type(seen[name]))
                    self.error_about(item, f"has the same name as another {other}")
                else:
                    seen[name] = item

    @property
    def made_up_names(self) -> bool:
        """Whether names come from JAudio metadata instead of Nintendo identifier conventions."""
        return self.archive.family in (Family.JAUDIO1, Family.JAUDIO2)

    def check_name(self, item: Item, name: str) -> None:
        if not name:
            kind = kind_name(type(item))
            self.error(f"empty {kind} name, expected None for no name", item)
        elif not name.isascii() or not name.isprintable():
            self.error_about(item, "has a name that isn't printable ASCII")
        elif not IDENTIFIER.fullmatch(name) and not self.made_up_names:
            message = "Nintendo's tools only allow letters, digits and _"
            self.warning(f"check {describe(item)}: {message}", item)

    def check_sounds(self) -> None:
        for sound in self.archive.sounds:
            self.check_sound(sound)

    def check_sound(self, sound: Sound) -> None:
        if type(sound) not in SOUND_FILES:
            message = "has an unsupported sound type"
            self.error_about(sound, message)
            return

        self.check_reference(sound, sound.file, SoundFile, self.files, "file")
        self.check_reference(sound, sound.player, Player, self.players, "player")

        self.check_range(sound, "volume", 0, U8_MAX)
        priorities = self.capabilities.max_priority
        self.check_range(sound, "player_priority", 0, priorities)
        self.check_range(sound, "remote_filter", 0, MAX_REMOTE_FILTER)
        self.check_range(sound, "pan_mode", PAN_MODE_DUAL, PAN_MODE_BALANCE)
        self.check_range(sound, "pan_curve", PAN_CURVE_SQRT, PAN_CURVE_LINEAR_0DB_CLAMP)
        self.check_range(sound, "actor_player_id", 0, ACTOR_PLAYER_COUNT - 1)
        self.check_user_params(sound)

        sound_3d = sound.sound_3d
        if sound_3d is not None:
            self.check_range(sound_3d, "flags", 0, U32_MAX, sound)
            curves = (DECAY_CURVE_LOG, DECAY_CURVE_LINEAR)
            self.check_range(sound_3d, "decay_curve", *curves, sound)
            self.check_decay_ratio(sound_3d.decay_ratio, sound)
            self.check_range(sound_3d, "doppler_factor", 0, U8_MAX, sound)

        self.check_sound_file(sound)

        if isinstance(sound, SequenceSound):
            self.check_sequence_sound(sound)
        elif isinstance(sound, StreamSound):
            self.check_stream_sound(sound)
        elif isinstance(sound, WaveSound):
            self.check_wave_sound(sound)

    def check_user_params(self, sound: Sound) -> None:
        params = sound.user_params
        stored = self.capabilities.user_params
        if not isinstance(params, list):
            self.error_about(sound, f"has user params {params!r}, expected a list")
        elif len(params) > stored:
            message = f"has {len(params)} user params, only {stored} are stored"
            self.error_about(sound, message)
        elif not all(is_number(value, 0, U32_MAX) for value in params):
            self.error_about(sound, f"has user params {params!r}, expected unsigned 32-bit integers")

    def check_sound_file(self, sound: Sound) -> None:
        file = sound.file
        if not isinstance(file, SoundFile) or file.is_external or file.is_empty:
            return

        expected = SOUND_FILES[type(sound)]
        archived = file.kind in (FileKind.SEQUENCE_ARCHIVE, FileKind.SEQUENCE_COLLECTION)
        archives = file.kind in self.support.versions
        if expected is FileKind.SEQUENCE and archived and archives:
            return

        if file.kind is not expected:
            magic = file.magic
            found = f"an {magic} file" if magic else "a file of unknown format"
            needed = expected.magic(self.archive.family)
            self.error_about(sound, f"plays {found}, it needs an {needed} file")

    def check_sequence_sound(self, sound: SequenceSound) -> None:
        self.check_banks_of(sound)
        self.check_range(sound, "channel_priority", 0, MAX_PRIORITY)
        self.check_range(sound, "start_offset", 0, U32_MAX)

        if self.check_range(sound, "track_flags", 0, U32_MAX):
            if sound.track_flags >> TRACKS:
                message = f"reserves tracks above {TRACKS - 1}"
                self.error_about(sound, f"{message}, sequences have {TRACKS}")
            elif not sound.track_flags & FIRST_TRACK:
                message = "does not reserve required starting track 0"
                self.error_about(sound, message)

        sequence = self.contents(sound.file)
        if not isinstance(sequence, Rseq) or not isinstance(sound.start_offset, int):
            return

        data = sequence.sequence_data
        if not 0 <= sound.start_offset < len(data):
            self.error_about(sound, "starts outside its sequence data")
            return

        # Readers with stored track flags skip an initial alloctrack command.
        skipped = self.stores(SequenceSound, "track_flags")
        if skipped and data[sound.start_offset] == Opcode.ALLOC_TRACK:
            message = "starts on an alloctrack command that the game skips"
            self.warning_about(sound, message)

    def check_banks_of(self, sound: SequenceSound) -> None:
        limit = self.capabilities.banks_per_sequence
        if not limit:
            return

        if not isinstance(sound.banks, list):
            self.error_about(sound, f"has banks {sound.banks!r}, expected a list")
        elif not any(bank is not None for bank in sound.banks):
            self.error_about(sound, "has no bank")
        elif len(sound.banks) > limit:
            message = f"has {len(sound.banks)} banks, the platform allows {limit}"
            self.error_about(sound, message)
        else:
            for bank in sound.banks:
                if bank is not None:
                    self.check_reference(sound, bank, Bank, self.banks, "bank")

    def check_stream_sound(self, sound: StreamSound) -> None:
        if self.check_range(sound, "channel_count", 0, U32_MAX):
            channels, most = sound.channel_count, self.capabilities.stream_channels
            if channels > most:
                message = f"reserves {channels} stream channels, at most {most} work"
                self.error_about(sound, message)

        if self.check_range(sound, "track_flags", 0, U32_MAX):
            tracks = self.capabilities.stream_tracks
            if not 0 < sound.track_flags < 1 << tracks:
                self.error_about(
                    sound,
                    f"has stream track flags {sound.track_flags!r}, "
                    f"expected a nonzero bitmask for tracks 0 through {tracks - 1}",
                )

        self.check_range(sound, "start_position", 0, U32_MAX)
        self.check_fx_sends(sound, sound.fx_sends)
        for track in sound.tracks or []:
            self.check_fx_sends(sound, track.fx_sends)

    def check_fx_sends(self, sound: StreamSound, sends: list[int]) -> None:
        buses = self.capabilities.aux_buses
        if not isinstance(sends, list):
            self.error_about(sound, f"has effect sends {sends!r}, expected a list")
        elif len(sends) > buses:
            platform = self.archive.platform.value
            message = f"sends to {len(sends)} effect buses, the {platform} has {buses}"
            self.error_about(sound, message)
        elif not all(is_number(value, 0, U8_MAX) for value in sends):
            self.error_about(sound, f"has effect sends {sends!r}, expected unsigned bytes")

    def check_wave_sound(self, sound: WaveSound) -> None:
        self.check_range(sound, "channel_priority", 0, MAX_PRIORITY)
        self.check_range(sound, "track_count", 0, U32_MAX)

        file = sound.file
        if isinstance(file, SoundFile):
            if file.is_external:
                message = "plays an external file, wave sounds need internal ones"
                self.error_about(sound, message)
            elif file.wave_archive is None and not file.is_empty:
                if not self.capabilities.wave_archive_items:
                    self.error_about(sound, "plays a file without a wave archive")

        if not self.check_range(sound, "index", 0, S32_MAX):
            return

        contents = self.contents(file)
        if isinstance(contents, Rwsd) and sound.index >= len(contents.wsds):
            count = len(contents.wsds)
            message = f"plays entry {sound.index}, but its file has {count}"
            self.error_about(sound, message)

    def check_sound_sets(self) -> None:
        """Check homogeneous sound sets and wave-sound heap coverage."""
        covered: set[int] = set()
        for sound_set in self.archive.sound_sets:
            if len({type(sound) for sound in sound_set.sounds}) > 1:
                self.error_about(sound_set, "covers multiple sound types but the game loads a set as one type")

            covered.update(id(sound) for sound in sound_set.sounds)

        if not self.capabilities.sound_sets:
            return

        for sound in self.archive.sounds:
            if isinstance(sound, WaveSound) and id(sound) not in covered:
                self.warning_about(sound, "needs a wave-sound set for loading into a player heap")

    def check_banks(self) -> None:
        for bank in self.archive.banks:
            self.check_reference(bank, bank.file, SoundFile, self.files, "file")
            if isinstance(bank.file, SoundFile):
                self.check_bank_file(bank, bank.file)

            if bank.wave_archives and not self.capabilities.wave_archive_items:
                self.error_about(
                    bank, "lists wave archives but this family requires the bank file to reference its own"
                )

    def check_bank_file(self, bank: Bank, file: SoundFile) -> None:
        if file.is_external:
            self.error_about(bank, "uses an external file, banks need internal ones")
        elif file.is_empty:
            self.check_no_data(file, bank, "uses a file without data")
        elif file.kind is not FileKind.BANK:
            magic = FileKind.BANK.magic(self.archive.family)
            self.error_about(bank, f"uses a file that isn't a bank ({magic})")
        elif file.wave_archive is None and not self.capabilities.wave_archive_items:
            message = "has no wave archive, none of its notes would play"
            self.error_about(bank, message)

    def check_players(self) -> None:
        used = {id(sound.player) for sound in self.archive.sounds}
        for player in self.archive.players:
            self.check_range(player, "playable_sound_count", 0, U8_MAX)
            self.check_range(player, "heap_size", 0, U32_MAX)
            if player.playable_sound_count == 0 and id(player) in used:
                message = "can't play any sounds, but sounds use it"
                self.warning_about(player, message)

    def check_limits(self) -> None:
        limits = self.archive.limits
        for name in COUNTED_LIMITS:
            self.check_range(limits, name, 0, U16_MAX)

        # Older formats allocate playback pools without these archive limits.
        if not self.stores(PlayerLimits, "sequence_sounds"):
            return

        kinds = {type(sound) for sound in self.archive.sounds}
        pools = [
            (SequenceSound, limits.sequence_sounds, "sequence sounds"),
            (StreamSound, limits.stream_sounds, "stream sounds"),
            (WaveSound, limits.wave_sounds, "wave sounds"),
        ]
        for kind, available, label in pools:
            if available == 0 and kind in kinds:
                message = "but no memory is reserved to play any"
                self.error(f"archive contains {label}, {message}", limits)

        for sound in self.archive.sounds:
            if isinstance(sound, SequenceSound):
                flags = sound.track_flags
                needed = flags.bit_count() if isinstance(flags, int) else None
                available, what = limits.sequence_tracks, "sequence tracks"
            elif isinstance(sound, StreamSound):
                needed = sound.channel_count
                available, what = limits.stream_channels, "stream channels"
            else:
                continue

            are_numbers = isinstance(needed, int) and isinstance(available, int)
            if are_numbers and needed > available:
                message = f"needs {needed} {what}, the archive reserves {available}"
                self.error_about(sound, message)

    def check_unused(self) -> None:
        unused = find_unused(self.archive, contents=False)
        for bank in unused.banks:
            self.warning_about(bank, "isn't played by any sequence sound")

        for wave_archive in unused.wave_archives:
            self.warning("wave archive is not used by any file", wave_archive)
