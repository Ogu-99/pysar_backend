"""Load Nitro archive items and resolve their numbered references.

load() fills a new SoundArchive and records the metadata needed for faithful saves. Sequence archives become sound sets.
The model skips an initial track-allocation command and stores its mask on the sound. Saving restores the binary start.

Bank wave-archive slots retain their hardware slot numbers even when preceding slots are empty.

A tolerant load reads past lost files, unreadable sequences and references to items that don't exist. It drops the
references, keeps the items and records a finding for each loss.
"""

from collections.abc import Callable, Sequence
from copy import copy
from typing import TYPE_CHECKING, Any, TypeVar

from pysar_core.binary import BinaryReader, Buffer, view_of
from pysar_core.errors import FormatError, PysarCoreError, UnsupportedError, reading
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
from pysar_core.model.findings import Report, explain, record_findings
from pysar_core.model.items import Bank, Group, GroupLoad, Player, SequenceSound, Sound, SoundSet, StreamSound, called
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


def load(archive: "SoundArchive", data: Buffer, *, tolerant: bool = False) -> None:
    """Populate an archive while borrowing embedded file buffers.

    Args:
        data: Keep the buffer unchanged for the archive's lifetime. Contiguous typed views are read as bytes.
        tolerant: Read past lost files and references. Each loss becomes a finding.
    """
    data = view_of(data).cast("B")
    loaded = sdat.read(data, tolerant=tolerant)
    layout = Layout()
    report = Report(tolerant=tolerant)
    loader = _Loader(loaded, archive, layout, report)
    loader.fill()
    reader = BinaryReader(data, ByteOrder.LITTLE)
    end = FileHeader.read(reader, sdat.MAGIC, sdat.VERSIONS, tolerant=tolerant).file_size
    archive.trailer = bytes(data[end:])
    record_layout(archive, layout)
    readable = file_versions(loaded.version)
    archive.target = loaded_target(archive, loaded.version, readable)
    _note_damage(report, loaded, loader, len(data), end)
    record_findings(archive, report.findings)


def _note_damage(report: Report, loaded: Sdat, loader: "_Loader", size: int, end: int) -> None:
    for damage in loaded.damage:
        if damage.kind == "version":
            report.note(
                "archive-version",
                f"The archive says it has version {loaded.version} but DS games don't use that version.",
            )
        elif damage.kind == "truncated":
            report.note("archive-truncated", f"The archive ends {end - size} bytes before the size its header gives.")
        elif damage.kind == "layout":
            report.note(
                "archive-layout",
                "The archive isn't laid out the way Nintendo's tools write it.",
                detail=str(damage.error),
            )
        elif damage.kind == "names" and damage.error is not None:
            report.damage(
                damage.error,
                "names-unreadable",
                f"{explain(damage.error, 'The table of names')} The items get made-up names like SEQ_0.",
                detail=str(damage.error),
            )
        elif damage.kind == "file" and damage.error is not None and damage.file_id is not None:
            file = loader.stored_file(damage.file_id)
            report.damage(
                damage.error,
                "file-outside-archive",
                f"File {damage.file_id} points past the end of the archive. Its data is lost.",
                () if file is None else (file,),
                file_id=damage.file_id,
            )


class _Loader:
    def __init__(self, loaded: Sdat, archive: "SoundArchive", layout: Layout, report: Report) -> None:
        self.loaded = loaded
        self.archive = archive
        self.layout = layout
        self.report = report
        self.unreadable_files: set[SoundFile] = set()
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
        noun = name.removesuffix("s").replace("_", " ")
        items = []
        for number in range(len(infos)):
            with reading(f"{noun} {number}"):
                items.append(load(number))

        gaps = Gaps.of(items)
        if gaps is not None:
            self.layout.gaps[name] = gaps

        self.names.record_table(name, infos)
        return items

    def wave_archive(self, number: int) -> WaveArchive | None:
        info = self.loaded.wave_archives[number]
        if info is None:
            return None

        single = bool(info.flags & WAVE_ARC_SINGLE_LOAD)
        lost = None
        try:
            data = lookup(self.loaded.files, info.file_id, "file")
        except FormatError as error:
            data, lost = memoryview(b""), error

        wave_archive = WaveArchive(data, load_individually=single)
        wave_archive.name = self.names.of("wave_archives", number, wave_archive)
        if lost is None:
            self.layout.wave_file_ids[wave_archive] = info.file_id
        else:
            self.dangling_file(lost, wave_archive, info.file_id)

        unknown = info.flags & ~WAVE_ARC_SINGLE_LOAD
        if unknown:
            self.layout.unknown_flags[wave_archive] = unknown

        return wave_archive

    def bank(self, number: int) -> Bank | None:
        info = self.loaded.banks[number]
        if info is None:
            return None

        bank = Bank(None, None)
        bank.name = self.names.of("banks", number, bank)
        # Some New Super Mario Bros. minigame banks leave their first two hardware slots empty.
        wave_archives: list[WaveArchive] = []
        slots = []
        used = [number for number in info.wave_arc_no if number != NO_WAVE_ARC]
        dangling: list[int] = []
        for slot, archive_number in enumerate(info.wave_arc_no):
            if archive_number == NO_WAVE_ARC:
                continue

            try:
                wave_archive = lookup(self.wave_archives, archive_number, "wave archive")
                if wave_archive is None:
                    raise FormatError(
                        f"bank {number!r} references unused wave archive {archive_number!r}", code="bad-reference"
                    )
            except FormatError as error:
                self.report.damage(
                    error,
                    "dangling-wave-archive",
                    f"{called(bank, start=True)} uses wave archive {archive_number} in slot {slot} but the archive has "
                    f"no wave archive {archive_number}. The slot is left empty.",
                    (bank,),
                    ids=used,
                    dangling=[len(dangling) + len(wave_archives)],
                )
                dangling.append(slot)
                continue

            wave_archives.append(wave_archive)
            slots.append(slot)

        bank.file = self.file(info.file_id, bank)
        in_order = slots == list(range(len(slots)))
        bank.wave_archives = wave_archives
        bank.wave_archive_slots = [] if in_order else slots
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

        key = object()
        name = self.names.of("sequences", number, key)
        code: Buffer = b""
        file = self.file(info.file_id, name)
        if file is not None:
            try:
                code = sseq.read(file.data).sequence_data
            except PysarCoreError as error:
                self.unreadable(error, file, f"The sequence file of {name}")

        sound = self.sequence_sound(info.file_id, (code, 0), info.param, name)
        self.names.rename(key, sound)
        return sound

    def sequence_archive(self, number: int) -> SoundSet | None:
        info = self.loaded.sequence_archives[number]
        if info is None:
            return None

        key = object()
        name = self.names.of("sequence_archives", number, key)
        file = self.file(info.file_id, name)
        sequence_archive = ssar.Ssar()
        if file is not None:
            try:
                sequence_archive = ssar.read(file.data)
            except PysarCoreError as error:
                self.unreadable(error, file, f"The file of sequence archive {name}")

        code = sequence_archive.sequence_data
        sounds: list[SequenceSound | None] = []
        for entry in sequence_archive.sequences:
            sound = None
            if entry is not None:
                start = (code, entry.offset)
                sound = self.sequence_sound(info.file_id, start, entry.param, name)

            sounds.append(sound)

        present = _present(sounds)
        sound_set = SoundSet(None, list(present))
        sound_set.name = name
        self.names.rename(key, sound_set)

        # With no sounds to retain the SSAR, the set must own its file directly.
        if not present:
            sound_set.file = file

        gaps = Gaps.of(sounds)
        if gaps is not None:
            self.layout.archive_gaps[sound_set] = gaps

        self.names.name_archived(number, sound_set, sounds)
        return sound_set

    def sequence_sound(self, file_id: int, start: tuple[Buffer, int], param: SeqParam, name: str) -> SequenceSound:
        code, offset = start
        tracks = FIRST_TRACK
        found = alloctrack_at(code, offset, NITRO) if offset < len(code) else None
        if found is not None:
            command, offset = found
            tracks |= command.tracks

        sound = SequenceSound(
            name=name,
            file=self.files.get(file_id),
            player=None,
            volume=param.volume,
            player_priority=param.player_prio,
            channel_priority=param.channel_prio,
            start_offset=offset,
            track_flags=tracks,
            banks=[None],
            **_unstored(SequenceSound),
        )
        sound.player = self.reference(self.players, param.player_no, "player", sound)
        sound.banks = [self.reference(self.banks, param.bank_no, "bank", sound)]
        return sound

    def stream(self, number: int) -> StreamSound | None:
        info = self.loaded.streams[number]
        if info is None:
            return None

        key = object()
        sound = StreamSound(
            name=self.names.of("streams", number, key),
            file=None,
            player=None,
            volume=info.volume,
            player_priority=info.player_prio,
            force_stereo=bool(info.flags & STRM_FORCE_STEREO),
            **_unstored(StreamSound),
        )
        self.names.rename(key, sound)
        sound.file = self.file(info.file_id, sound.name)
        sound.player = self.reference(self.stream_players, info.player_no, "stream player", sound)
        unknown = info.flags & ~STRM_FORCE_STEREO
        if unknown:
            self.layout.unknown_flags[sound] = unknown

        return sound

    def group(self, number: int) -> Group | None:
        info = self.loaded.groups[number]
        if info is None:
            return None

        group = Group(None)
        group.name = self.names.of("groups", number, group)
        group.loads = self.group_loads(info, group)
        return group

    def group_loads(self, info: GroupInfo, group: Group) -> list[GroupLoad]:
        loads = []
        for item in info.item:
            try:
                load = load_of(item, self._loadable)
            except FormatError as error:
                self.report.damage(
                    error,
                    "dangling-group-load",
                    f"{called(group, start=True)} loads {_kind_name(item.type)} {item.index} but the archive has no "
                    f"{_kind_name(item.type)} {item.index}. The load is left out.",
                    (group,),
                )
                continue

            if group_item_of(load, item.index) != item:
                self.layout.group_items[load] = (load.item, load.parts, item)

            loads.append(load)

        return loads

    def _loadable(self, table: str, index: int) -> object | None:
        items: Sequence[object | None] = getattr(self, table)
        return lookup(items, index, table.replace("_", " ")[:-1])

    def file(self, file_id: int, user: object) -> SoundFile | None:
        """Return a sound file. A tolerant load returns None for IDs of files that don't exist."""
        file = self.files.get(file_id)
        if file is None:
            error = FormatError(f"file ID {file_id!r} does not refer to a sound file", code="bad-reference")
            self.dangling_file(error, user, file_id)

        return file

    def dangling_file(self, error: FormatError, user: object, file_id: int) -> None:
        name = user if isinstance(user, str) else called(user, start=True)
        self.report.damage(
            error,
            "dangling-file",
            f"{name} uses file {file_id} but the archive has no file {file_id}. It has no data.",
            (user,) if not isinstance(user, str) else (),
            file_id=file_id,
        )

    def reference(self, items: Sequence[ItemT | None], index: int, what: str, sound: Sound) -> ItemT | None:
        """Resolve a numbered reference of a sound. Empty table entries resolve to None.

        A tolerant load also leaves references outside the table empty.
        """
        try:
            return lookup(items, index, what)
        except FormatError as raised:
            error = raised

        kind = "dangling-bank" if what == "bank" else "dangling-player"
        self.report.damage(
            error,
            kind,
            f"{called(sound, start=True)} uses {what} {index} but the archive has no {what} {index}. It has no "
            f"{what} now.",
            (sound,),
            ids=[index],
            dangling=[0],
        )
        return None

    def unreadable(self, error: PysarCoreError, file: SoundFile, subject: str) -> None:
        """Report a file that doesn't parse. Sequences that share the file report it once."""
        if file in self.unreadable_files:
            return

        self.unreadable_files.add(file)
        self.report.damage(
            error, "file-unreadable", f"{explain(error, subject)} Its sounds can't play.", (file,), detail=str(error)
        )

    def stored_file(self, file_id: int) -> StoredFile | None:
        """Find the file or wave archive loaded from a file ID."""
        file = self.files.get(file_id)
        if file is not None:
            return file

        found = [each for each, number in self.layout.wave_file_ids.items() if number == file_id]
        return found[0] if found else None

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

    def rename(self, key: object, item: object) -> None:
        """Move a generated name recorded under a stand-in key to the item made later."""
        generated = self.layout.generated_names.pop(key, None)
        if generated is not None:
            self.layout.generated_names[item] = generated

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


def _kind_name(item_type: int) -> str:
    return {0: "sequence", 1: "bank", 2: "wave archive", 3: "sequence archive"}.get(item_type, "item")


def _present(items: Sequence[ItemT | None]) -> list[ItemT]:
    return [item for item in items if item is not None]


def _unstored(kind: type) -> dict[str, Any]:
    unstored = CAPABILITIES[Family.NITRO].unstored
    return {name: copy(value) for (owner, name), value in unstored.items() if issubclass(kind, owner)}
