"""Load JAudio1 AAF sections into editable archive items.

load() builds the sound categories and resolves bank wave systems. Companion paths are declared here and populated
later by companions.attach_companions(). Unsupported section layouts fail before an editable archive is returned.
A tolerant load reads past banks and wave systems it can't parse and records a finding for each.
"""

from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from pysar_core.binary import Buffer, view_of
from pysar_core.errors import FormatError, PysarCoreError, UnsupportedError
from pysar_core.formats import Detected, FileKind
from pysar_core.formats.jaudio import aaf, barc, ibnk0, sound_table, stream_list, wsys
from pysar_core.formats.jaudio.common import VERSION
from pysar_core.model.files import SoundFile, WaveArchive
from pysar_core.model.findings import Report, explain, record_findings
from pysar_core.model.items import Bank
from pysar_core.model.jaudio1.ids import engine_number, named_engine
from pysar_core.model.jaudio1.layout import (
    SEQUENCE_FOLDER,
    SEQUENCE_RARC,
    STREAM_FOLDER,
    WAVE_FOLDER,
    Layout,
    record_layout,
)
from pysar_core.model.jaudio1.tables import TableFiles, load_table, sequence_name, stream_name
from pysar_core.model.jaudio1.versions import file_versions
from pysar_core.model.jaudio_game.profiles import Clues, detect_game
from pysar_core.model.loaders import loaded_target
from pysar_core.platform import Family, Platform

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

BANK_NAME = "BANK_{}"
TAKEN_NAME = "{}_{}"


def declared(kind: FileKind) -> Detected:
    """Describe headerless JAudio1 companion bytes before their data is available."""
    family = Family.JAUDIO1
    magic = kind.magic(family)
    return Detected(magic, kind, family, Platform.GAMECUBE, VERSION.of(family), 0)


def load(archive: "SoundArchive", data: Buffer, *, tolerant: bool = False) -> None:
    """Fill a new archive from an AAF without reading companion files.

    Args:
        data: Contiguous buffers are borrowed. Keep them unchanged while the archive is open.
        tolerant: Read past banks, wave systems and table records that can't be read. Each becomes a finding.
    """
    data = view_of(data).cast("B")
    init_data = aaf.read(data)
    table_data = init_data.data_of(aaf.SOUND_TABLE)
    if table_data is None:
        raise FormatError("cannot load AAF data without a sound table")

    table_section = init_data.section(aaf.SOUND_TABLE)
    if table_section is not None and table_section.split:
        raise UnsupportedError("cannot load an AAF with a three-part sound table, such as Super Mario Sunshine's")

    index_data = init_data.data_of(aaf.SEQUENCE_ARCHIVE)
    list_data = init_data.data_of(aaf.STREAM_LIST)
    layout = Layout(
        init_data,
        sound_table.read(table_data),
        None if index_data is None else barc.read(index_data),
        None if list_data is None else stream_list.read(list_data),
    )
    index = layout.sequence_index
    if index is None:
        layout.sequence_archive = SEQUENCE_RARC
    else:
        layout.sequence_archive = f"{SEQUENCE_FOLDER}/{index.archive_name}"

    layout.game = detect_game(Family.JAUDIO1, _clues(layout))
    layout.opened_size = len(data)
    report = Report(tolerant=tolerant)
    _Loader(archive, layout, report).fill()
    record_layout(archive, layout)
    archive.target = loaded_target(archive, VERSION, file_versions(VERSION))
    record_findings(archive, report.findings)


class _Loader:
    def __init__(self, archive: "SoundArchive", layout: Layout, report: Report) -> None:
        self.archive = archive
        self.layout = layout
        self.report = report
        self.wave_systems: list[tuple[SoundFile, wsys.Wsys]] = []
        self.wave_archives: dict[str, WaveArchive] = {}
        self.streams: list[SoundFile] = []
        self._indexed: dict[int, tuple[SoundFile, str]] | None = None

    def fill(self) -> None:
        init_data = self.layout.init_data
        banks = [SoundFile(entry.data) for entry in init_data.entries(aaf.BANKS)]
        for entry in init_data.entries(aaf.WAVE_SYSTEMS):
            system_data = aaf.wave_system_data(entry)
            file = SoundFile(system_data, declared=declared(FileKind.WAVE_SYSTEM))
            try:
                system = wsys.read(system_data)
            except PysarCoreError as error:
                self.report.damage(
                    error,
                    "file-unreadable",
                    f"{explain(error, 'A wave system')} Banks that use it can't play.",
                    (file,),
                    detail=str(error),
                )
                system = wsys.Wsys()

            self.wave_systems.append((file, system))
            for group in system.groups:
                self.wave_archive(group.name)

        listed = self.layout.streams
        self.streams = [
            SoundFile(external_path=f"{STREAM_FOLDER}/{entry.name}")
            for entry in ([] if listed is None else listed.streams)
        ]
        archive = self.archive
        archive.banks = [self.bank(file) for file in banks]
        layout = self.layout
        layout.bank_files = [(file, file.snapshot()) for file in banks]
        layout.system_files = [(file, file.snapshot()) for file, _ in self.wave_systems]
        files = TableFiles(self.engine(), self.sequence, self.stream, named_engine(layout), self.report)
        loaded = load_table(self.layout.table, files, self.layout)
        archive.sounds = loaded.sounds
        archive.sound_sets = loaded.sound_sets
        archive.players = loaded.players
        engine = [] if layout.engine is None else [layout.engine]
        sequences = [*self.layout.sequence_files.values()]
        archive.files = [
            *banks,
            *(file for file, _ in self.wave_systems),
            *(file for file in engine if file not in sequences),
            *sequences,
            *self.streams,
        ]
        archive.wave_archives = list(self.wave_archives.values())
        layout.stream_files = list(self.streams)

    def bank(self, file: SoundFile) -> Bank:
        try:
            contents = ibnk0.read(file.data)
        except PysarCoreError as error:
            bank = Bank(BANK_NAME.format(len(self.archive.banks)), file)
            self.report.damage(
                error, "file-unreadable", f"{explain(error, 'A bank')} It can't play.", (file, bank), detail=str(error)
            )
            return bank

        named = _wave_system_ids(contents)
        systems = [(system_file, system) for system_file, system in self.wave_systems if system.wsys_id in named]
        wave_archives = [self.wave_archive(group.name) for _, system in systems for group in system.groups]
        return Bank(
            BANK_NAME.format(contents.bank_id), file, wave_archives, wave_system=systems[0][0] if systems else None
        )

    def wave_archive(self, name: str) -> WaveArchive:
        key = name.casefold()
        found = self.wave_archives.get(key)
        if found is None:
            path = f"{WAVE_FOLDER}/{name}"
            kind = declared(FileKind.WAVE_ARCHIVE)
            stem = PurePosixPath(name).stem
            found = WaveArchive(name=stem, external_path=path, declared=kind)
            self.wave_archives[key] = found

        return found

    def engine(self) -> SoundFile | None:
        named = self.layout.game.se_engine_file
        if named is not None and self.layout.sequence_index is None:
            # Pikmin 2 names se.bms in game code. Companion discovery matches the RARC member by name.
            path = f"{self.layout.sequence_archive}/{named}"
            kind = declared(FileKind.SEQUENCE)
            self.layout.engine = SoundFile(external_path=path, declared=kind)
            return self.layout.engine

        found = self.sequence(engine_number(self.layout))
        self.layout.engine = None if found is None else found[0]
        return self.layout.engine

    def sequence(self, number: int) -> tuple[SoundFile, str] | None:
        if self.layout.sequence_index is None:
            return self.numbered(number)

        if self._indexed is None:
            self._indexed = self.indexed()

        return self._indexed.get(number)

    def numbered(self, file_id: int) -> tuple[SoundFile, str]:
        files = self.layout.sequence_files
        file = files.get(file_id)
        if file is None:
            path = f"{self.layout.sequence_archive}/{file_id}"
            file = SoundFile(external_path=path, declared=declared(FileKind.SEQUENCE))
            files[file_id] = file

        return file, sequence_name(file_id, None)

    def indexed(self) -> dict[int, tuple[SoundFile, str]]:
        index = self.layout.sequence_index
        folder = self.layout.sequence_archive
        found: dict[int, tuple[SoundFile, str]] = {}
        if index is None or folder is None:
            return found

        taken: set[str] = set()
        files = self.layout.sequence_files
        for number, entry in enumerate(index.entries):
            if entry.is_alias:
                continue

            name = entry.name
            while name.casefold() in taken:
                name = TAKEN_NAME.format(name, number)

            taken.add(name.casefold())
            path = f"{folder}/{name}"
            files[number] = SoundFile(external_path=path, declared=declared(FileKind.SEQUENCE))

        for number, entry in enumerate(index.entries):
            file = files[index.real_index(number)]
            found[number] = file, sequence_name(number, entry.name)

        return found

    def stream(self, index: int) -> tuple[SoundFile, str] | None:
        listed = self.layout.streams
        if listed is None or not 0 <= index < len(listed.streams):
            return None

        name = listed.streams[index].name
        return self.streams[index], stream_name(index, PurePosixPath(name).stem)


def _clues(layout: Layout) -> Clues:
    index, listed = layout.sequence_index, layout.streams
    sequences = [] if index is None else [entry.name for entry in index.entries]
    streams = [] if listed is None else [entry.name for entry in listed.streams]
    return Clues(streams=streams, sequences=sequences)


def _wave_system_ids(bank: ibnk0.Ibnk0) -> set[int]:
    found = set()
    for program in bank.programs:
        if isinstance(program, ibnk0.Instrument):
            for key_region in program.key_regions:
                found |= {region.wsys_id for region in key_region.velocities}
        elif isinstance(program, ibnk0.DrumSet):
            for key in program.keys:
                if key is not None:
                    found |= {region.wsys_id for region in key.velocities}

    return found
