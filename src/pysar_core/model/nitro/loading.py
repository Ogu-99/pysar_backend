"""Load Nitro archive items and resolve their numbered references.

load() fills a new SoundArchive and records the metadata needed for faithful saves. Sequence archives become sound sets.
The model skips an initial track-allocation command and stores its mask on the sound. Saving restores the binary start.

Bank wave-archive slots retain their hardware slot numbers even when preceding slots are empty.
"""

from collections.abc import Callable, Sequence
from copy import copy
from typing import TYPE_CHECKING, Any, TypeVar

from pysar_core.binary import BinaryReader, Buffer, view_of
from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.formats.nitro import sdat, ssar, sseq
from pysar_core.formats.nitro.common import FileHeader
from pysar_core.formats.nitro.sdat import (
    NO_CHANNEL,
    NO_WAVE_ARC,
    STRM_FORCE_STEREO,
    WAVE_ARC_SINGLE_LOAD,
    GroupInfo,
    Sdat,
    SeqParam,
    Symbols,
)
from pysar_core.model.capabilities import CAPABILITIES
from pysar_core.model.files import SoundFile, StoredFile, WaveArchive
from pysar_core.model.items import Bank, Group, GroupLoad, Player, SequenceSound, Sound, SoundSet, StreamSound
from pysar_core.model.loaders import loaded_target, lookup
from pysar_core.model.nitro.groups import group_item_of, load_of
from pysar_core.model.nitro.layout import Gaps, Layout, Names, record_layout
from pysar_core.model.nitro.memory import record_loaded
from pysar_core.model.nitro.storing import CHANNELS
from pysar_core.model.nitro.versions import file_versions
from pysar_core.platform import ByteOrder, Family
from pysar_core.sequence.bytecode import alloctrack_at
from pysar_core.sequence.commands import FIRST_TRACK
from pysar_core.sequence.dialect import NITRO

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

ItemT = TypeVar("ItemT")

GENERATED_NAME_PREFIXES = {
    "sequences": "SEQ",
    "sequence_archives": "SEQARC",
    "banks": "BANK",
    "wave_archives": "WAVE_ARCHIVE",
    "players": "PLAYER",
    "groups": "GROUP",
    "stream_players": "STRM_PLAYER",
    "streams": "STRM",
}
ARCHIVED_NAME_PATTERN = "SEQARC_{}_SEQ_{}"


def load(archive: "SoundArchive", data: Buffer) -> None:
    """Populate an archive while borrowing embedded file buffers.

    Args:
        data: Keep the buffer unchanged for the archive's lifetime. Contiguous typed views are read as bytes.
    """
    data = view_of(data).cast("B")
    loaded = sdat.read(data)
    layout = Layout()
    _Loader(loaded, archive, layout).fill()
    reader = BinaryReader(data, ByteOrder.LITTLE)
    end = FileHeader.read(reader, sdat.MAGIC, sdat.VERSIONS).file_size
    archive.trailer = bytes(data[end:])
    record_layout(archive, layout)
    readable = file_versions(loaded.version)
    archive.target = loaded_target(archive, loaded.version, readable)


class _Loader:
    def __init__(self, loaded: Sdat, archive: "SoundArchive", layout: Layout) -> None:
        self.loaded = loaded
        self.archive = archive
        self.layout = layout
        self.names = _Names(loaded.symbols, layout)
        self.wave_archive_ids = {info.file_id for info in loaded.wave_archives if info is not None}
        self.files: dict[int, SoundFile] = {}
        self.wave_archives: list[WaveArchive | None] = []
        self.banks: list[Bank | None] = []
        self.players: list[Player | None] = []
        self.stream_players: list[Player | None] = []
        self.sequences: list[SequenceSound | None] = []
        self.sequence_archives: list[SoundSet | None] = []

    def fill(self) -> None:
        loaded, archive = self.loaded, self.archive
        for file_id, data in enumerate(loaded.files):
            if file_id not in self.wave_archive_ids:
                self.files[file_id] = SoundFile(data)

        archive.files = list(self.files.values())
        self.wave_archives = self.table("wave_archives", self.wave_archive)
        archive.wave_archives = _present(self.wave_archives)
        self.banks = self.table("banks", self.bank)
        archive.banks = _present(self.banks)
        self.players = self.table("players", self.player)
        self.stream_players = self.table("stream_players", self.stream_player)
        archive.players = _present([*self.players, *self.stream_players])

        self.sequences = self.table("sequences", self.sequence)
        sounds: list[Sound] = list(_present(self.sequences))
        self.sequence_archives = self.table("sequence_archives", self.sequence_archive)
        archive.sound_sets = _present(self.sequence_archives)
        for sound_set in archive.sound_sets:
            sounds += sound_set.sounds

        sounds += _present(self.table("streams", self.stream))
        archive.sounds = sounds
        archive.groups = _present(self.table("groups", self.group))
        archive.names_left_out = loaded.symbols is None
        self.layout.file_order = self.file_order()
        self.layout.file_alignment = loaded.file_alignment
        self.layout.padded_sizes = loaded.padded_sizes
        record_loaded(archive, self.layout, loaded, self.loaded_entries())

    def table(self, name: str, load: Callable[[int], ItemT | None]) -> list[ItemT | None]:
        infos: Sequence[object] = getattr(self.loaded, name)
        items = [load(number) for number in range(len(infos))]
        gaps = Gaps.of(items)
        if gaps is not None:
            self.layout.gaps[name] = gaps

        self.names.record_table(name, infos)
        return items

    def wave_archive(self, number: int) -> WaveArchive | None:
        info = self.loaded.wave_archives[number]
        if info is None:
            return None

        data = lookup(self.loaded.files, info.file_id, "file")
        single = bool(info.flags & WAVE_ARC_SINGLE_LOAD)
        wave_archive = WaveArchive(data, load_individually=single)
        self.layout.wave_file_ids[wave_archive] = info.file_id
        wave_archive.name = self.names.of("wave_archives", number, wave_archive)
        unknown = info.flags & ~WAVE_ARC_SINGLE_LOAD
        if unknown:
            self.layout.unknown_flags[wave_archive] = unknown

        return wave_archive

    def bank(self, number: int) -> Bank | None:
        info = self.loaded.banks[number]
        if info is None:
            return None

        # Some New Super Mario Bros. minigame banks leave their first two hardware slots empty.
        wave_archives = []
        slots = []
        for slot, archive_number in enumerate(info.wave_arc_no):
            if archive_number == NO_WAVE_ARC:
                continue

            wave_archive = lookup(self.wave_archives, archive_number, "wave archive")
            if wave_archive is None:
                raise FormatError(f"bank {number!r} references unused wave archive {archive_number!r}")

            wave_archives.append(wave_archive)
            slots.append(slot)

        file = self.file(info.file_id)
        in_order = slots == list(range(len(slots)))
        bank = Bank(None, file, wave_archives, [] if in_order else slots)
        bank.name = self.names.of("banks", number, bank)
        return bank

    def player(self, number: int) -> Player | None:
        info = self.loaded.players[number]
        if info is None:
            return None

        player = Player(None, info.seq_max, info.heap_size, info.alloc_ch_bit_flag)
        player.name = self.names.of("players", number, player)
        return player

    def stream_player(self, number: int) -> Player | None:
        info = self.loaded.stream_players[number]
        if info is None:
            return None

        count = info.num_channels
        if count > CHANNELS:
            raise UnsupportedError(f"stream player {number!r} has {count!r} channels, expected at most {CHANNELS}")

        player = Player(None, stream_channels=list(info.ch_no_list[:count]))
        player.name = self.names.of("stream_players", number, player)
        unused = info.ch_no_list[count:]
        if any(channel != NO_CHANNEL for channel in unused):
            self.layout.unused_channels[player] = unused

        return player

    def sequence(self, number: int) -> SequenceSound | None:
        info = self.loaded.sequences[number]
        if info is None:
            return None

        data = lookup(self.loaded.files, info.file_id, "file")
        code = sseq.read(data).sequence_data
        sound = self.sequence_sound(info.file_id, (code, 0), info.param)
        sound.name = self.names.of("sequences", number, sound)
        return sound

    def sequence_archive(self, number: int) -> SoundSet | None:
        info = self.loaded.sequence_archives[number]
        if info is None:
            return None

        data = lookup(self.loaded.files, info.file_id, "file")
        sequence_archive = ssar.read(data)
        code = sequence_archive.sequence_data
        sounds: list[SequenceSound | None] = []
        for entry in sequence_archive.sequences:
            sound = None
            if entry is not None:
                start = (code, entry.offset)
                sound = self.sequence_sound(info.file_id, start, entry.param)

            sounds.append(sound)

        present = _present(sounds)
        sound_set = SoundSet(None, list(present))
        sound_set.name = self.names.of("sequence_archives", number, sound_set)

        # With no sounds to retain the SSAR, the set must own its file directly.
        if not present:
            sound_set.file = self.file(info.file_id)

        gaps = Gaps.of(sounds)
        if gaps is not None:
            self.layout.archive_gaps[sound_set] = gaps

        self.names.name_archived(number, sound_set, sounds)
        return sound_set

    def sequence_sound(self, file_id: int, start: tuple[Buffer, int], param: SeqParam) -> SequenceSound:
        code, offset = start
        tracks = FIRST_TRACK
        found = alloctrack_at(code, offset, NITRO)
        if found is not None:
            command, offset = found
            tracks |= command.tracks

        return SequenceSound(
            name=None,
            file=self.file(file_id),
            player=lookup(self.players, param.player_no, "player"),
            volume=param.volume,
            player_priority=param.player_prio,
            channel_priority=param.channel_prio,
            start_offset=offset,
            track_flags=tracks,
            banks=[lookup(self.banks, param.bank_no, "bank")],
            **_unstored(SequenceSound),
        )

    def stream(self, number: int) -> StreamSound | None:
        info = self.loaded.streams[number]
        if info is None:
            return None

        sound = StreamSound(
            name=None,
            file=self.file(info.file_id),
            player=lookup(self.stream_players, info.player_no, "stream player"),
            volume=info.volume,
            player_priority=info.player_prio,
            force_stereo=bool(info.flags & STRM_FORCE_STEREO),
            **_unstored(StreamSound),
        )
        sound.name = self.names.of("streams", number, sound)
        unknown = info.flags & ~STRM_FORCE_STEREO
        if unknown:
            self.layout.unknown_flags[sound] = unknown

        return sound

    def group(self, number: int) -> Group | None:
        info = self.loaded.groups[number]
        if info is None:
            return None

        group = Group(None, loads=self.group_loads(info))
        group.name = self.names.of("groups", number, group)
        return group

    def group_loads(self, info: GroupInfo) -> list[GroupLoad]:
        loads = []
        for item in info.item:
            load = load_of(item, self._loadable)
            if group_item_of(load, item.index) != item:
                self.layout.group_items[load] = (load.item, load.parts, item)

            loads.append(load)

        return loads

    def _loadable(self, table: str, index: int) -> object | None:
        items: Sequence[object | None] = getattr(self, table)
        return lookup(items, index, table.replace("_", " ")[:-1])

    def file(self, file_id: int) -> SoundFile:
        file = self.files.get(file_id)
        if file is None:
            raise FormatError(f"file ID {file_id!r} does not refer to a sound file")

        return file

    def loaded_entries(self) -> list[tuple[object, int]]:
        loaded = self.loaded
        tables: list[tuple[Sequence[Any], Sequence[object | None]]] = [
            (loaded.sequences, self.sequences),
            (loaded.sequence_archives, self.sequence_archives),
            (loaded.banks, self.banks),
            (loaded.wave_archives, self.wave_archives),
        ]
        return [
            (item, info.file_id)
            for infos, items in tables
            for info, item in zip(infos, items, strict=True)
            if info is not None and item is not None
        ]

    def file_order(self) -> list[StoredFile] | None:
        loaded = self.loaded
        order: dict[int, None] = {}
        tables: list[Sequence[Any]] = [
            loaded.sequences,
            loaded.sequence_archives,
            loaded.banks,
            loaded.wave_archives,
            loaded.streams,
        ]
        for infos in tables:
            order.update((info.file_id, None) for info in infos if info is not None)

        if list(order) == list(range(len(loaded.files))):
            return None

        wave_archives: dict[int, list[WaveArchive]] = {}
        for info, wave_archive in zip(loaded.wave_archives, self.wave_archives, strict=True):
            if info is not None and wave_archive is not None:
                wave_archives.setdefault(info.file_id, []).append(wave_archive)

        return [
            file
            for file_id in range(len(loaded.files))
            for file in (wave_archives[file_id] if file_id in wave_archives else [self.files[file_id]])
        ]


class _Names:
    def __init__(self, symbols: Symbols | None, layout: Layout) -> None:
        self.symbols = symbols
        self.layout = layout

    def of(self, table: str, number: int, item: object) -> str:
        names: Sequence[str | None] = []
        if self.symbols is not None and table == "sequence_archives":
            names = [each.name for each in self.symbols.sequence_archives]
        elif self.symbols is not None:
            names = getattr(self.symbols, table)

        name = names[number] if number < len(names) else None
        return name or self.generated_name(item, f"{GENERATED_NAME_PREFIXES[table]}_{number}", name)

    def name_archived(self, archive_number: int, sound_set: SoundSet, sounds: list[SequenceSound | None]) -> None:
        symbols = self.symbols
        archives = symbols.sequence_archives if symbols is not None else []
        names: list[str | None] | None = []
        if archive_number < len(archives):
            names = archives[archive_number].sequences

        if names is None:
            self.layout.unnamed_sequences.add(sound_set)
            names = []
        elif symbols is not None:
            self.layout.names[sound_set] = Names(len(sounds), list(names))

        for index, sound in enumerate(sounds):
            if sound is not None:
                name = names[index] if index < len(names) else None
                generated = ARCHIVED_NAME_PATTERN.format(archive_number, index)
                sound.name = name or self.generated_name(sound, generated, name)

    def record_table(self, table: str, infos: Sequence[object]) -> None:
        if self.symbols is None:
            return

        entries = len(infos)
        names: list[str | None]
        if table == "sequence_archives":
            names = [each.name for each in self.symbols.sequence_archives]
            self.layout.unused_sequence_names = {
                number: symbol.sequences
                for number, symbol in enumerate(self.symbols.sequence_archives[:entries])
                if infos[number] is None
            }
            self.layout.extra_sequence_names = [each.sequences for each in self.symbols.sequence_archives[entries:]]
        else:
            names = getattr(self.symbols, table)

        self.layout.names[table] = Names(entries, list(names))

    def generated_name(self, item: object, name: str, original: str | None) -> str:
        if self.symbols is not None:
            self.layout.generated_names[item] = (name, original)

        return name


def _present(items: Sequence[ItemT | None]) -> list[ItemT]:
    return [item for item in items if item is not None]


def _unstored(kind: type) -> dict[str, Any]:
    unstored = CAPABILITIES[Family.NITRO].unstored
    return {name: copy(value) for (owner, name), value in unstored.items() if issubclass(kind, owner)}
