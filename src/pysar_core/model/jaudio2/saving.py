"""Serialize an editable JAudio2 archive back into BAA commands.

The writer preserves command placement and compression where possible. Companion files are written separately by
companion_writing.
"""

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from pysar_core.binary import Parts
from pysar_core.errors import UnsupportedError, WriteError
from pysar_core.formats import yaz0
from pysar_core.formats.jaudio import baa, bsc, bsft, bst, bstn, wsys
from pysar_core.formats.jaudio.baa import Baa, BaaCommand
from pysar_core.model.external_files import path_parts
from pysar_core.model.files import Serialized, SoundFile, StoredFile, WaveArchive
from pysar_core.model.items import Bank, SequenceSound, StreamSound, describe
from pysar_core.model.jaudio2.layout import WAVE_FOLDER, Layout, layout_of
from pysar_core.model.jaudio2.sequence_archive import sequence_ids
from pysar_core.model.jaudio2.storing import NOT_LOADED, StoredTable, stored_table, stream_path
from pysar_core.model.jaudio2.trailer import StoredItems, trailer_of

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

# New wave systems load every group because they have no game-specific scene schedule.
NEW_LOAD_MASK = 0xFFFFFFFF
SLOTS = 255


@dataclass(frozen=True, slots=True)
class Saved:
    """Keep rebuilt commands and tables with their provenance order."""

    baa: Baa
    table: StoredTable
    items: StoredItems


def save_parts(archive: "SoundArchive", *, reuse_file_block: bool = True) -> Parts:
    """Serialize the root archive and provenance without writing companions."""
    layout = _layout(archive)
    stored = saved(archive)
    data = baa.write(stored.baa)
    return Parts([root_data(layout, data), trailer_of(archive, order=stored.items)])


def saved(archive: "SoundArchive") -> Saved:
    layout = _layout(archive)
    check_tables(layout)
    archive.check_storable()
    table = stored_table(archive)
    builder = _Commands(archive, layout, table)
    commands = Baa(builder.commands())
    return Saved(commands, table, builder.item_order(commands))


def root_data(layout: Layout, data: bytes) -> bytes:
    root = layout.root
    if root is not None and root.baa == data:
        return root.data

    if not layout.compressed:
        return data

    found = layout.compressed_data.get(id(layout))
    if found is not None and found[0] == data:
        return found[1]

    compressed = yaz0.compress(data)
    layout.compressed_data[id(layout)] = (data, compressed)
    return compressed


def check_tables(layout: Layout) -> None:
    if layout.tables_checked:
        return

    for command, _ in layout.all_commands():
        data = command.data
        if command.tag == b"bst " and data is not None:
            bst.check_layout(data)
        elif command.tag == b"bstn" and data is not None:
            bstn.check_layout(data)

    layout.tables_checked = True


def _layout(archive: "SoundArchive") -> Layout:
    layout = layout_of(archive)
    if layout is None:
        raise UnsupportedError(NOT_LOADED)

    return layout


class _Commands:
    def __init__(self, archive: "SoundArchive", layout: Layout, table: StoredTable) -> None:
        self.archive = archive
        self.layout = layout
        self.table = table
        self.serialized = Serialized()
        self.files = set(map(id, archive.files))
        self.slots: dict[int, int] = {}
        self.banks = set(map(id, archive.banks))
        self.stored: set[int] = set()
        self.moved_systems: set[int] = set()
        self.command_files: dict[int, StoredFile] = {}
        self.command_banks: dict[int, Bank] = {}

    def file_command(self, command: BaaCommand, file: StoredFile) -> BaaCommand:
        self.command_files[id(command)] = file
        return command

    def item_order(self, archive: Baa) -> StoredItems:
        commands = list(archive.all_commands())
        internal = [self.command_files[id(command)] for command in commands if id(command) in self.command_files]
        banks = [self.command_banks[id(command)] for command in commands if id(command) in self.command_banks]
        files = self.file_order(internal)
        waves = self.wave_archive_order(commands)
        return StoredItems(self.table.sounds, banks, self.table.players, files, waves)

    def file_order(self, internal: list[StoredFile]) -> list[StoredFile]:
        stored = set(map(id, internal))
        sequences: dict[int, StoredFile] = {}
        streams: dict[str, StoredFile] = {}
        for sound in self.table.sounds:
            file = sound.file
            if file is None or id(file) in stored:
                continue

            if isinstance(sound, SequenceSound):
                sequences.setdefault(id(file), file)
            elif isinstance(sound, StreamSound):
                streams.setdefault(stream_path(self.archive, self.layout, file).casefold(), file)

        referenced = {*stored, *sequences}
        ids = sequence_ids(self.archive)
        extra = sorted(
            (file for file in self.archive.files if id(file) in ids and id(file) not in referenced),
            key=lambda file: ids[id(file)],
        )
        return [*internal, *sequences.values(), *streams.values(), *extra]

    def wave_archive_order(self, commands: list[BaaCommand]) -> list[WaveArchive | None]:
        available: dict[str, WaveArchive] = {}
        for file in self.archive.wave_archives:
            name = self.layout.wave_names.get(file)
            if name is None and file.external_path is not None:
                name = "/".join(path_parts(file.external_path)).casefold().removeprefix(f"{WAVE_FOLDER.casefold()}/")
            if name is not None:
                available[name.casefold()] = file

        named: dict[str, WaveArchive | None] = {}
        for command in commands:
            if command.tag != b"ws  " or command.data is None:
                continue

            for group in wsys.read(command.data).groups:
                key = group.name.casefold()
                named.setdefault(key, available.get(key))

        return list(named.values())

    def commands(self) -> list[BaaCommand]:
        loaded = self.layout.commands
        for command, file in self.layout.all_commands():
            if command.tag == b"ws  " and file is not None and id(file) in self.files:
                self.slots[id(file)] = command.values[0]

        systems = self.relocated_wave_systems() + self.new_wave_systems()
        commands = self.stored_commands(loaded)
        first_bank = next(
            (index for index, each in enumerate(commands) if each.tag in (b"bnk ", baa.COLLECTION)), len(commands)
        )
        # Existing banks can be reassigned to a new system. Collections may contain those banks too.
        commands[first_bank:first_bank] = systems
        commands += [self.bank_command(bank) for bank in self.archive.banks if id(bank) not in self.stored]
        last_music = max(
            (index for index, each in enumerate(commands) if each.tag == b"bms "), default=len(commands) - 1
        )
        commands[last_music + 1 : last_music + 1] = self.new_music()

        if _in_command_order(loaded):
            # New files follow command order when the original archive has no separate placement constraints.
            for command in commands:
                command.rank = None

        return commands

    def stored_commands(self, loaded: list[tuple[BaaCommand, StoredFile | None]]) -> list[BaaCommand]:
        commands: list[BaaCommand] = []
        for command, file in loaded:
            made: BaaCommand | None = None
            tag = command.tag
            if tag in (b"bst ", b"bstn", b"bsc ", b"bsft"):
                made = self.table_command(command)
            elif tag == b"ws  ":
                if file is not None and id(file) in self.files and id(file) not in self.moved_systems:
                    made = self.file_command(replace(command, data=self.data(file)), file)
            elif tag == b"bnk ":
                bank = self.layout.command_banks.get(id(command))
                if bank is not None and id(bank) in self.banks:
                    made = self.bank_command(bank, command)
                    self.stored.add(id(bank))
            elif tag == b"bms ":
                commands.extend(self.music_commands(command, file))
            elif tag == baa.COLLECTION:
                inner = self.layout.collections.get(id(command), [])
                archives = [Baa(self.stored_commands(each)) for each in inner]
                made = replace(command, data=None, archives=archives)
            else:
                made = command

            if made is not None:
                commands.append(made)

        return commands

    def relocated_wave_systems(self) -> list[BaaCommand]:
        active: dict[int, StoredFile] = {}
        for command, file in self.layout.all_commands():
            if command.tag == b"ws  " and file is not None and id(file) in self.files:
                active[command.values[0]] = file
            elif command.tag == b"bnk ":
                bank = self.layout.command_banks.get(id(command))
                if bank is None or id(bank) not in self.banks:
                    continue

                system = bank.wave_system
                slot = self.slots.get(id(system))
                if system is not None and slot is not None and active.get(slot) is not system:
                    self.moved_systems.add(id(system))

        loaded_banks = {id(bank) for bank in self.layout.command_banks.values()}
        for bank in self.archive.banks:
            if id(bank) in loaded_banks:
                continue

            system = bank.wave_system
            slot = self.slots.get(id(system))
            if system is not None and slot is not None and active.get(slot) is not system:
                self.moved_systems.add(id(system))

        commands = []
        for command, file in self.layout.all_commands():
            if command.tag != b"ws  " or file is None or id(file) not in self.moved_systems:
                continue

            # Reusing the old slot early would change other banks' bindings. Reserve a separate slot instead.
            slot = self.slots[id(file)] = self.free_slot()
            moved = replace(command, values=(slot, command.values[1]), data=self.data(file))
            commands.append(self.file_command(moved, file))

        return commands

    def new_wave_systems(self) -> list[BaaCommand]:
        aligned = any(command.aligned for command, _ in self.layout.all_commands() if command.tag == b"ws  ")
        made = []
        for bank in self.archive.banks:
            system = bank.wave_system
            if system is None:
                raise WriteError(f"cannot save {describe(bank)} without a wave system")

            if id(system) not in self.files:
                raise WriteError(f"cannot save {describe(bank)} with a wave system outside the archive")

            if id(system) in self.slots:
                continue

            slot = self.free_slot()
            self.slots[id(system)] = slot
            values = (slot, NEW_LOAD_MASK)
            command = BaaCommand(b"ws  ", values, self.data(system), aligned=aligned)
            made.append(self.file_command(command, system))

        return made

    def table_command(self, command: BaaCommand) -> BaaCommand | None:
        table = self.table
        if command.tag == b"bst ":
            return replace(command, data=bst.write(table.table))

        if command.tag == b"bstn":
            return replace(command, data=bstn.write(table.names))

        if command.tag == b"bsft":
            loaded = self.layout.stream_table
            pool = [] if loaded is None else list(loaded.pool)
            paths = table.stream_files or []
            return replace(command, data=bsft.write(bsft.Bsft(paths, pool)))

        collection = table.collection
        if collection is None:
            return None

        stored = bsc.read(self.serialized.data(collection))
        if table.effects is not None:
            stored.groups = table.effects

        return self.file_command(replace(command, data=bsc.write(stored)), collection)

    def music_commands(self, command: BaaCommand, file: StoredFile | None) -> list[BaaCommand]:
        ids = None if file is None else self.table.music_ids.get(id(file))
        if not ids or file is None or id(file) not in self.files:
            return []

        return [self.file_command(replace(command, values=(sound_id,), data=self.data(file)), file) for sound_id in ids]

    def new_music(self) -> list[BaaCommand]:
        held = {id(file) for command, file in self.layout.all_commands() if command.tag == b"bms "}
        made: list[BaaCommand] = []
        files = {id(file): file for file in self.archive.files}
        for file_id, ids in self.table.music_ids.items():
            if file_id not in held and file_id in files:
                file = files[file_id]
                made.extend(
                    self.file_command(BaaCommand(b"bms ", (sound_id,), self.data(file)), file) for sound_id in ids
                )

        return made

    def bank_command(self, bank: Bank, loaded: BaaCommand | None = None) -> BaaCommand:
        system = bank.wave_system
        assert system is not None
        values = (self.slots[id(system)],)
        file = bank.file
        data = self.data(file)
        assert file is not None
        command = BaaCommand(b"bnk ", values, data) if loaded is None else replace(loaded, values=values, data=data)
        self.command_banks[id(command)] = bank
        return self.file_command(command, file)

    def free_slot(self) -> int:
        taken = set(self.slots.values())
        taken |= {command.values[0] for command, _ in self.layout.all_commands() if command.tag == b"ws  "}
        slot = next((slot for slot in range(SLOTS) if slot not in taken), None)
        if slot is None:
            raise WriteError(f"cannot add a wave system: all {SLOTS!r} BAA slots are occupied")

        return slot

    def data(self, file: StoredFile | None) -> bytes | memoryview:
        if file is None or id(file) not in self.files:
            raise WriteError("cannot save BAA command: its file is missing from the archive")

        if not isinstance(file, SoundFile) or file.is_empty:
            raise WriteError("cannot save BAA command: its sound file has no data")

        return self.serialized.data(file)


def _in_command_order(loaded: list[tuple[BaaCommand, StoredFile | None]]) -> bool:
    commands = [command for command, _ in loaded]
    ranks = [command.rank for command in commands if command.rank is not None]
    plain = not any(command.aligned or command.archives for command in commands)
    return plain and ranks == sorted(ranks)
