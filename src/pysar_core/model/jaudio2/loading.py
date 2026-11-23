"""Load BAA commands and sound tables into a JAudio2 archive.

The loader assigns banks to the wave-system slots active at each command. External sequence and wave files are attached
separately by companions. A tolerant load reads past wave systems it can't parse and banks whose wave-system slot is
empty, and records a finding for each.
"""

from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from pysar_core.binary import Buffer, view_of
from pysar_core.errors import FormatError, PysarCoreError, UnsupportedError
from pysar_core.formats import Detected, FileKind, yaz0
from pysar_core.formats.jaudio import baa, bsc, bsft, bst, bstn, ibnk, ibnk0, wsys
from pysar_core.formats.jaudio.baa import Baa, BaaCommand
from pysar_core.formats.jaudio.common import VERSION
from pysar_core.formats.pysar_trailer import Kind
from pysar_core.formats.support import Target
from pysar_core.model.external_files import path_parts
from pysar_core.model.files import SoundFile, StoredFile, WaveArchive
from pysar_core.model.findings import Report, explain, record_findings
from pysar_core.model.items import Bank, called
from pysar_core.model.jaudio2.layout import SEQUENCE_ARCHIVE, WAVE_FOLDER, Layout, Root, record_layout
from pysar_core.model.jaudio2.tables import MADE_UP_GROUP, MADE_UP_SECTION, TableFiles, load_table
from pysar_core.model.jaudio2.trailer import provenance_of, split
from pysar_core.model.jaudio2.versions import file_versions
from pysar_core.model.jaudio_game.discovery import stream_names
from pysar_core.model.jaudio_game.profiles import Clues, detect_game
from pysar_core.model.loaders import loaded_target
from pysar_core.platform import Family, Platform

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

SUPPORTED_COMMANDS = (b"bst ", b"bstn", b"bsc ", b"ws  ", b"bnk ", b"bms ", b"bsft", baa.COLLECTION)
DEFAULT_PLATFORM = Platform.WII
MADE_UP_BANK = "BANK_{}"
GROUP_NUMBER = "_"


def declared(kind: FileKind, platform: Platform = DEFAULT_PLATFORM) -> Detected:
    family = Family.JAUDIO2
    magic = kind.magic(family)
    return Detected(magic, kind, family, platform, VERSION.of(family), 0)


def load(archive: "SoundArchive", data: Buffer, *, tolerant: bool = False) -> None:
    """Populate an archive from BAA bytes and an optional provenance trailer.

    Args:
        tolerant: Read past wave systems and banks that can't be read. Each becomes a finding.
    """
    root, trailer = split(view_of(data).cast("B"))
    compressed = yaz0.is_yaz0(root)
    held = yaz0.decompress(root) if compressed else bytes(root)
    loaded = baa.read(held)
    game = detect_game(Family.JAUDIO2, clues_of(loaded))
    platform = game.platform or platform_of(loaded)
    archive.target = Target.newest(platform, Family.JAUDIO2)
    layout = Layout(compressed, root=Root(bytes(root), held), loaded_baa=len(held))
    layout.game = game
    report = Report(tolerant=tolerant)
    _Loader(archive, loaded, layout, report).fill()
    record_layout(archive, layout)
    archive.target = loaded_target(archive, VERSION, file_versions(VERSION))
    archive.provenance = provenance_of(archive, trailer)
    layout.pending_file_marks = {
        index - len(archive.files) for (index,) in trailer.marks.get(Kind.FILE, ()) if index >= len(archive.files)
    }
    record_findings(archive, report.findings)


def platform_of(loaded: Baa) -> Platform:
    banks = [command.data for command in loaded.all_commands() if command.tag == b"bnk " and command.data is not None]
    if banks and all(ibnk0.version_of(data) == ibnk0.VERSION for data in banks):
        return Platform.GAMECUBE

    return DEFAULT_PLATFORM


def clues_of(loaded: Baa) -> Clues:
    tables = {
        command.tag: command.data
        for command in loaded.commands
        if command.tag in (b"bst ", b"bstn", b"bsft") and command.data is not None
    }
    table_data = tables.get(b"bst ")
    if table_data is None:
        return Clues()

    table = bst.read(table_data, check=False)
    names_data = tables.get(b"bstn")
    names = None if names_data is None else bstn.read(names_data, check=False)
    sections = []
    for index, section in enumerate(table.sections):
        named = names.sections[index] if names and index < len(names.sections) else None
        name = named.name if named else MADE_UP_SECTION.format(index)
        groups = [
            named.groups[group].name if named and group < len(named.groups) else MADE_UP_GROUP.format(index, group)
            for group in range(len(section.groups))
        ]
        sections.append((name, groups))

    files = tables.get(b"bsft")
    stream_table = None if files is None else bsft.read(files)
    paths = dict.fromkeys(path.casefold() for path in table_stream_paths(table, stream_table))
    return Clues(sections, stream_names(paths))


def table_stream_paths(table: bst.Bst, stream_table: bsft.Bsft | None) -> list[str]:
    paths = []
    for section in table.sections:
        for group in section.groups:
            for index, sound in enumerate(group.sounds):
                path = stream_path_of(sound, index, stream_table)
                if path is not None:
                    paths.append(path)

    return paths


def stream_path_of(record: bst.Sound, index: int, stream_table: bsft.Bsft | None) -> str | None:
    if isinstance(record, bst.StreamSound):
        return record.path

    if bst.kind_of(record) != bst.KIND_STREAM or stream_table is None:
        return None

    paths = stream_table.paths
    return paths[index] if index < len(paths) else None


class _Loader:
    def __init__(self, archive: "SoundArchive", loaded: Baa, layout: Layout, report: Report) -> None:
        self.archive = archive
        self.loaded = loaded
        self.layout = layout
        self.report = report
        self.platform = archive.platform
        self.wave_systems: dict[int, tuple[SoundFile, wsys.Wsys]] = {}
        self.wave_archives: dict[str, WaveArchive] = {}
        self.sequences: dict[int, SoundFile] = {}
        self.streams: dict[str, SoundFile] = {}
        self.table: BaaCommand | None = None
        self.names: BaaCommand | None = None
        self.collection: SoundFile | None = None

    def fill(self) -> None:
        self.layout.commands = self.commands(self.loaded)

        table = self.table
        if table is None or table.data is None:
            raise FormatError("cannot load a BAA without a sound table")

        collection = self.collection
        starts = None if collection is None else collection.peek_contents()
        files = TableFiles(
            collection, starts, self.sequence, self.stream, self.layout.static_sequences, self.layout.stream_table
        )
        read_names = None
        names = self.names
        if names is not None and names.data is not None:
            read_names = bstn.read(names.data, check=False)

        read_table = bst.read(table.data, check=False)
        loaded = load_table(read_table, read_names, files, self.layout)
        archive = self.archive
        archive.sounds = loaded.sounds
        archive.sound_sets = loaded.sound_sets
        archive.players = loaded.players
        archive.files += [*self.sequences.values(), *self.streams.values()]
        archive.wave_archives = list(self.wave_archives.values())

    def commands(self, loaded: Baa) -> list[tuple[BaaCommand, StoredFile | None]]:
        commands = []
        for command in loaded.commands:
            commands.append((command, self.command(command)))
            if command.archives is not None:
                # Collection members load in order. Banks use the wave-system slot active at their command.
                self.layout.collections[id(command)] = [self.commands(member) for member in command.archives]

        return commands

    def command(self, command: BaaCommand) -> StoredFile | None:
        file = self.file_of(command)
        tag = command.tag
        if tag == b"bnk " and isinstance(file, SoundFile):
            bank = self.bank(command, file)
            self.archive.banks.append(bank)
            self.layout.command_banks[id(command)] = bank
        elif tag == b"bst ":
            self.table = _only(self.table, command)
        elif tag == b"bstn":
            self.names = _only(self.names, command)
        elif tag == b"bsft" and command.data is not None:
            if self.layout.stream_table is not None:
                raise UnsupportedError("cannot load a BAA with multiple stream-file tables")

            self.layout.stream_table = bsft.read(command.data)
        elif tag == b"bsc " and isinstance(file, SoundFile):
            if self.collection is not None:
                raise UnsupportedError("cannot load a BAA with multiple SE collections")

            self.collection = file
        elif tag == b"bms " and file is not None:
            sound_id = command.values[0]
            if sound_id in self.layout.static_sequences:
                raise UnsupportedError(f"cannot load multiple embedded sequences for sound ID {sound_id!r}")

            self.layout.static_sequences[sound_id] = file

        return file

    def file_of(self, command: BaaCommand) -> StoredFile | None:
        tag, data = command.tag, command.data
        if tag not in SUPPORTED_COMMANDS:
            raise UnsupportedError(f"cannot load unsupported BAA command {tag!r}")

        if data is None or tag in (b"bst ", b"bstn", b"bsft", baa.COLLECTION):
            return None

        if tag == b"bsc ":
            if not bsc.is_bsc(data):
                raise FormatError(f"cannot load SE collection with signature {bytes(data[:2])!r}, expected b'SC'")

            kind = FileKind.SEQUENCE_COLLECTION
        elif tag == b"bms ":
            kind = FileKind.SEQUENCE
        elif tag == b"ws  ":
            kind = FileKind.WAVE_SYSTEM
        else:
            kind = FileKind.BANK

        file = SoundFile(data, declared=declared(kind, self.platform))
        self.archive.files.append(file)
        if tag == b"ws  ":
            slot = command.values[0]
            try:
                system = wsys.read(data)
            except PysarCoreError as error:
                self.report.damage(
                    error,
                    "file-unreadable",
                    f"{explain(error, f'Wave system {slot}')} Banks that use it can't play.",
                    (file,),
                    detail=str(error),
                )
                system = wsys.Wsys()

            self.wave_systems[slot] = (file, system)
            groups = self.wave_systems[slot][1].groups
            self.layout.filled_groups[file] = filled_groups(groups)
            for group in groups:
                self.wave_archive(group.name)

        return file

    def bank(self, command: BaaCommand, file: SoundFile) -> Bank:
        slot = command.values[0]
        found = self.wave_systems.get(slot)
        if found is None:
            bank_id = ibnk.bank_number(command.data or b"")
            bank = Bank(MADE_UP_BANK.format(bank_id), file)
            self.report.damage(
                FormatError(f"cannot load bank from missing wave-system slot {slot!r}", code="bad-reference"),
                "dangling-wave-system",
                f"{called(bank, start=True)} uses wave system {slot} but the archive has none in that slot. It can't "
                "play.",
                (bank,),
            )
            return bank

        system_file, system = found
        bank_id = ibnk.bank_number(command.data or b"")
        names = [group.name for group in system.groups]
        return Bank(
            self.bank_name(names, bank_id), file, [self.wave_archive(name) for name in names], wave_system=system_file
        )

    def bank_name(self, groups: list[str], bank_id: int) -> str:
        taken = {bank.name for bank in self.archive.banks if bank.name is not None}
        return made_up_bank_name(groups, bank_id, taken)

    def wave_archive(self, name: str) -> WaveArchive:
        key = name.casefold()
        found = self.wave_archives.get(key)
        if found is None:
            path = f"{WAVE_FOLDER}/{name}"
            kind = declared(FileKind.WAVE_ARCHIVE, self.platform)
            stem = PurePosixPath(name).stem
            found = WaveArchive(name=stem, external_path=path, declared=kind)
            self.wave_archives[key] = found
            self.layout.wave_names[found] = name

        return found

    def sequence(self, file_id: int) -> SoundFile:
        found = self.sequences.get(file_id)
        if found is None:
            path = f"{SEQUENCE_ARCHIVE}/{file_id}"
            kind = declared(FileKind.SEQUENCE, self.platform)
            found = SoundFile(external_path=path, declared=kind)
            self.sequences[file_id] = found
            self.layout.sequence_ids[found] = file_id

        return found

    def stream(self, path: str) -> SoundFile:
        key = path.casefold()
        found = self.streams.get(key)
        if found is None:
            rooted = path if path.startswith(("/", "\\")) else f"/{path}"
            from_table = self.layout.stream_table is not None
            external = folder_relative(rooted if from_table else path)
            found = SoundFile(external_path=external)
            self.streams[key] = found
            self.layout.stream_paths[found] = path

        return found


def made_up_bank_name(groups: list[str], bank_id: int, taken: set[str]) -> str:
    stems = {PurePosixPath(name).stem.rpartition(GROUP_NUMBER)[0] for name in groups}
    if len(stems) == 1 and "" not in stems and not stems & taken:
        return stems.pop()

    return MADE_UP_BANK.format(bank_id)


def filled_groups(groups: list[wsys.WaveGroup]) -> tuple[int, ...]:
    return tuple(index for index, group in enumerate(groups) if group.waves)


def folder_relative(path: str) -> str:
    parts = path_parts(path)
    if not path.startswith(("/", "\\")) or len(parts) < 2:
        return path

    return "/".join(parts[1:])


def _only(found: BaaCommand | None, command: BaaCommand) -> BaaCommand:
    if found is not None:
        raise UnsupportedError(f"cannot load a BAA with multiple {command.tag!r} commands")

    return command
