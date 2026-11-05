"""Rebuild a JAudio1 AAF and its packed sequence data from model items.

build() validates editable sound categories and retains opaque loaded sections. problems() runs the same conversion
without stopping at the first validation error. companion_writing writes the resulting external data to disk.
"""

import math
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from pysar_core.binary import Buffer, Parts
from pysar_core.errors import PysarCoreError, WriteError
from pysar_core.formats import FileKind
from pysar_core.formats.jaudio import aaf, afc, barc, ibnk0, sound_table, stream_list, wsys
from pysar_core.formats.jaudio.aaf import Aaf, AafEntry, AafSection, Place
from pysar_core.formats.jaudio.barc import Barc, BarcEntry
from pysar_core.formats.jaudio.common import NAME_ENCODING
from pysar_core.formats.jaudio.sound_table import Category, SoundInfo, SoundTable
from pysar_core.formats.jaudio.stream_list import StreamEntry, StreamList
from pysar_core.model.files import Serialized, SoundFile
from pysar_core.model.items import SequenceSound, Sound, StreamSound, describe
from pysar_core.model.jaudio1.ids import Categories, categories_of, engine_file, named_engine, sequence_number
from pysar_core.model.jaudio1.layout import STREAM_FOLDER, Layout, layout_of
from pysar_core.model.jaudio1.tables import FORMAT_INDIRECT, FORMAT_PITCH, FORMAT_VOLUME, format_of
from pysar_core.platform import Family

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

FROM_SCRATCH = "cannot save a new JAudio1 archive. Open an existing game's AAF"
# Reserve one byte for the NUL terminator expected by the game.
MAX_SEQUENCE_NAME = 13
MAX_STREAM_NAME = 15
U8_MAX = 0xFF
U32_MAX = 0xFFFFFFFF
# Defaults match Luigi's Mansion when no record exists to copy.
_NEW_RECORDS = {
    sound_table.SEQUENCE_CATEGORY: SoundInfo(priority=0x40, track_number=0),
    sound_table.STREAM_CATEGORY: SoundInfo(priority=0x40, track_number=0),
}
NEW_RECORD = SoundInfo()
# BARC defaults match Luigi's Mansion music entries.
NEW_ENTRY = BarcEntry()


@dataclass(slots=True)
class Saved:
    """Keep serialized root data and an optional packed-sequence destination."""

    init_data: bytes
    sequences: tuple[str, bytes] | None = None


def save_parts(archive: "SoundArchive", *, reuse_file_block: bool = True) -> Parts:
    """Serialize the AAF after validating supported edits.

    Args:
        reuse_file_block: Required by the family interface. JAudio1 always rebuilds its sections.
    """
    return Parts([build(archive).init_data])


def build(archive: "SoundArchive") -> Saved:
    """Build the AAF and any packed sequence data without writing files."""
    archive.check_storable()
    return _Saving(archive, strict=True).saved()


def problems(archive: "SoundArchive") -> list[tuple[object, str]]:
    """Collect save-time diagnostics without changing archive items."""
    if layout_of(archive) is None:
        return [(archive, FROM_SCRATCH)]

    saving = _Saving(archive, strict=False)
    try:
        saving.saved()
    except PysarCoreError as error:
        saving.problems.append((archive, f"can't be saved: {error}"))

    return saving.problems


class _Saving:
    def __init__(self, archive: "SoundArchive", *, strict: bool) -> None:
        layout = layout_of(archive)
        found = categories_of(archive)
        if layout is None or found is None:
            raise WriteError(FROM_SCRATCH)

        self.archive = archive
        self.layout = layout
        self.categories: Categories = found
        self.strict = strict
        self.problems: list[tuple[object, str]] = []
        self.serialized = Serialized()

    def fail(self, item: object, message: str, *, cause: Exception | None = None) -> None:
        if self.strict:
            raise WriteError(f"cannot save {describe(item)}: {message}") from cause

        self.problems.append((item, message))

    def saved(self) -> Saved:
        for sound in self.categories.unplaced:
            self.fail(sound, _UNPLACED)

        table = self.table()
        index, sequences = self.sequences()
        listed = self.streams()
        init_data = self.init_data(table, index, listed)
        return Saved(init_data, sequences)

    def table(self) -> SoundTable:
        old = self.layout.table
        header = old.header
        categories = list(header.categories)
        records: list[SoundInfo] = []
        for category in self.category_order():
            sounds = self.categories.sounds.get(category, [])
            self.check_category(category, sounds)
            first = len(records)
            records += [self.record(category, index, sound) for index, sound in enumerate(sounds)]
            if sounds or header.categories[category].count:
                categories[category] = Category(len(sounds), first if sounds else 0)

        return SoundTable(replace(header, categories=tuple(categories)), records)

    def category_order(self) -> list[int]:
        header = self.layout.table.header
        used = [index for index, each in enumerate(header.categories) if each.count]
        used.sort(key=lambda index: header.categories[index].first)
        added = sorted(set(self.categories.sounds) - set(used))
        return used + added

    def check_category(self, category: int, sounds: list[Sound]) -> None:
        if category >= sound_table.SE_CATEGORY_COUNT:
            return

        old = self.layout.table.header.categories[category]
        if not old.count:
            if sounds:
                self.fail(sounds[0], f"the SE engine has no tracks for category {category!r}")

            return

        if not sounds:
            self.fail(self.archive, f"sound scenes still allocate tracks for empty category {category!r}")
            return

        engine = engine_file(self.layout)
        grown = engine is not None and self._engine_changed(engine)
        for index, sound in enumerate(sounds):
            self.check_effect(sound, category, index, old.count, grown, engine)

    def check_effect(
        self, sound: Sound, category: int, index: int, count: int, grown: bool, engine: SoundFile | None
    ) -> None:
        if not isinstance(sound, SequenceSound) or sound.file is not engine:
            self.fail(sound, _NOT_IN_ENGINE)
            return

        known = self.layout.id_of(sound)
        if known is not None and known.category != category:
            self.fail(
                sound, f"the SE engine code belongs to category {known.category!r}. It cannot move to {category!r}"
            )
        elif known is not None and known.index != index:
            self.fail(sound, f"the SE engine code belongs to index {known.index!r}. It cannot move to {index!r}")
        elif known is None and index >= count and not grown:
            self.fail(sound, f"the SE engine category {category!r} has only {count!r} entries. Use add_sound_effect()")

    def _engine_changed(self, engine: SoundFile) -> bool:
        on_disk = self.layout.on_disk
        opened = None if on_disk is None else on_disk.opened.get(id(engine))
        if opened is None:
            return False

        return not engine.matches_snapshot(opened[1], self.serialized)

    def record(self, category: int, index: int, sound: Sound) -> SoundInfo:
        known = self.layout.id_of(sound)
        base = known.record if known is not None else self.template(category, sound)
        info_format = format_of(self.layout.table, category)
        volume = list(base.volume)
        if info_format & FORMAT_VOLUME and self.byte(sound, "volume", sound.volume):
            volume[0] = sound.volume

        pitch = base.pitch
        if isinstance(sound, StreamSound) and info_format & FORMAT_PITCH and self.pitch(sound, sound.pitch):
            pitch = sound.pitch

        priority = base.priority
        if self.byte(sound, "player priority", sound.player_priority):
            priority = sound.player_priority

        flag = base.flag
        switches = sound.game_switches
        if isinstance(switches, int) and 0 <= switches <= U32_MAX:
            flag = switches
        else:
            self.fail(sound, f"game switches must be in 0..{U32_MAX!r}, got {switches!r}")

        return replace(base, flag=flag, priority=priority, pitch=pitch, volume=tuple(volume))

    def template(self, category: int, sound: Sound) -> SoundInfo:
        given = self.layout.templates.get(id(sound))
        if given is not None and given[0] is sound:
            return given[1]

        old = self.layout.table.category(category)
        return old[-1] if old else _NEW_RECORDS.get(category, NEW_RECORD)

    def byte(self, sound: Sound, what: str, value: object) -> bool:
        if isinstance(value, int) and 0 <= value <= U8_MAX:
            return True

        self.fail(sound, f"{what} must be in 0..255, got {value!r}")
        return False

    def pitch(self, sound: Sound, value: object) -> bool:
        if isinstance(value, int | float) and math.isfinite(value) and value > 0:
            return True

        self.fail(sound, f"pitch must be positive and finite, got {value!r}")
        return False

    def sequences(self) -> tuple[Barc | None, tuple[str, bytes] | None]:
        sounds = self.categories.sounds.get(sound_table.SEQUENCE_CATEGORY, [])
        for sound in sounds:
            self.check_music(sound)

        index = self.layout.sequence_index
        if index is None:
            if self.music_changed(sounds):
                self.fail(self.archive, _NO_BARC)

            return None, None

        if format_of(self.layout.table, sound_table.SEQUENCE_CATEGORY) & (FORMAT_INDIRECT):
            if self.music_changed(sounds):
                self.fail(self.archive, _INDIRECT)

            return None, None

        changed = self.music_changed(sounds)
        entries, data = self.entries(index, sounds)
        if any(each is not None and not len(each) for each in data):
            # Without companion data the original BARC must remain unchanged.
            if changed:
                self.fail(self.archive, _UNHELD)

            return None, None

        placed, packed = barc.pack(Barc(index.archive_name, entries), data)
        path = self.layout.sequence_archive or index.archive_name
        return placed, (path, packed)

    def check_music(self, sound: Sound) -> None:
        file = sound.file if isinstance(sound, SequenceSound) else None
        if file is None:
            self.fail(sound, "is music without a sequence")
            return

        # BMS has no signature. Unrecognized raw bytes are treated as sequence code.
        detected = file.detected
        if detected is None:
            return

        own = detected.family is Family.JAUDIO1
        if not own or detected.kind is not FileKind.SEQUENCE:
            self.fail(sound, "plays a file that isn't a JAudio1 sequence (BMS)")

    def music_changed(self, sounds: list[Sound]) -> bool:
        index = self.layout.sequence_index
        loaded = [] if index is None else index.entries
        if len(sounds) != len(loaded) and index is not None:
            return True

        on_disk = self.layout.on_disk
        for number, sound in enumerate(sounds):
            known = self.layout.id_of(sound)
            if known is None or known.index != number:
                return True

            if index is not None and sound.name != sound_name_of(self.layout, sound):
                return True

            file = sound.file
            original = self.original_file(number)
            if file is None or file is not original:
                return True

            opened = None if on_disk is None else on_disk.opened.get(id(file))
            if opened is not None and not file.matches_snapshot(opened[1], self.serialized):
                return True

            if opened is None and not file.is_empty:
                return True

        return False

    def original_file(self, number: int) -> SoundFile | None:
        index = self.layout.sequence_index
        if index is not None:
            if not 0 <= number < len(index.entries):
                return None

            return self.layout.sequence_files.get(index.real_index(number))

        if number == named_engine(self.layout):
            return self.layout.engine

        return self.layout.sequence_files.get(sequence_number(self.layout, number))

    def entries(self, index: Barc, sounds: list[Sound]) -> tuple[list[BarcEntry], list[Buffer | None]]:
        entries: list[BarcEntry] = []
        data: list[Buffer | None] = []
        first: dict[int, int] = {}
        for number, sound in enumerate(sounds):
            file = sound.file
            if file is None:
                continue

            old = self.old_entry(index, sound)
            name = self.entry_name(index, sound, old)
            played = first.get(id(file))
            if played is not None:
                entries.append(replace(old, name=name, alias=played))
                data.append(None)
                continue

            first[id(file)] = number
            entries.append(replace(old, name=name, alias=barc.NO_ALIAS))
            data.append(self.serialized.data(file))

        return entries, data

    def old_entry(self, index: Barc, sound: Sound) -> BarcEntry:
        known = self.layout.id_of(sound)
        music = known is not None and known.category == sound_table.SEQUENCE_CATEGORY
        if known is not None and music and 0 <= known.index < len(index.entries):
            return index.entries[known.index]

        return NEW_ENTRY

    def entry_name(self, index: Barc, sound: Sound, old: BarcEntry) -> str:
        known = self.layout.id_of(sound)
        music = known is not None and known.category == sound_table.SEQUENCE_CATEGORY
        if known is not None and music and sound.name == sound_name_of(self.layout, sound):
            return index.entries[known.index].name

        name = sound.name or ""
        try:
            raw = name.encode(NAME_ENCODING)
        except UnicodeEncodeError as error:
            self.fail(sound, f"the BARC requires an ASCII name, got {name!r}", cause=error)
            return old.name

        if len(raw) > MAX_SEQUENCE_NAME:
            self.fail(sound, f"name {name!r} exceeds the BARC limit of {MAX_SEQUENCE_NAME!r} bytes")
            return name[:MAX_SEQUENCE_NAME]

        return name

    def streams(self) -> StreamList | None:
        sounds = self.categories.sounds.get(sound_table.STREAM_CATEGORY, [])
        listed = self.layout.streams
        if listed is None:
            if sounds:
                self.fail(sounds[0], "the AAF has no stream list for this sound")

            return None

        if format_of(self.layout.table, sound_table.STREAM_CATEGORY) & FORMAT_INDIRECT:
            return self.indirect_streams(sounds, listed)

        entries = [self.stream_entry(sound, listed) for sound in sounds]
        kept = [entry for entry in entries if entry is not None]
        # Preserve trailing stream-list entries that no sound-table record uses.
        files = self.layout.stream_files
        if len(kept) == len(sounds) and len(sounds) < len(listed.streams):
            played = [sound.file for sound in sounds]
            if all(file is files[at] for at, file in enumerate(played)):
                kept += listed.streams[len(sounds) :]

        return StreamList(kept, named=listed.named)

    def indirect_streams(self, sounds: list[Sound], listed: StreamList) -> StreamList:
        entries = list(listed.streams)
        for sound in sounds:
            known = self.layout.id_of(sound)
            if known is None or known.category != sound_table.STREAM_CATEGORY:
                self.fail(sound, "cannot add a stream to an indirect stream table")
                continue

            resource = known.record.offset_no
            if sound.file is not self.layout.stream_files[resource]:
                self.fail(sound, f"cannot change the file of indirect stream entry {resource!r}")
                continue

            entry = self.stream_entry(sound, listed)
            if entry is not None:
                entries[resource] = entry

        return StreamList(entries, named=listed.named)

    def stream_entry(self, sound: Sound, listed: StreamList) -> StreamEntry | None:
        file = sound.file if isinstance(sound, StreamSound) else None
        path = None if file is None else file.external_path
        if file is None or path is None:
            self.fail(sound, "is a stream without a file next to the archive")
            return None

        name = PurePosixPath(path).name
        folder = PurePosixPath(path).parent
        original = self.original_stream(file)
        if original is not None:
            old_path = PurePosixPath(original.name)
            if name.casefold() == old_path.name.casefold():
                name = original.name

        folders = {
            PurePosixPath(each.external_path or "").parent.as_posix().casefold() for each in self.layout.stream_files
        } or {STREAM_FOLDER.casefold()}
        if folder.as_posix().casefold() not in folders:
            self.fail(sound, f"stream path {path!r} is outside the supported folders {sorted(folders)!r}")

        try:
            raw = name.encode(NAME_ENCODING)
        except UnicodeEncodeError as error:
            raw = b""
            self.fail(sound, f"stream path {path!r} has a non-ASCII filename", cause=error)

        # Pikmin 2 stores full stream names without fixed-size fields or copied headers.
        if listed.named:
            return StreamEntry(name)

        if len(raw) > MAX_STREAM_NAME:
            self.fail(sound, f"stream filename {name!r} exceeds {MAX_STREAM_NAME!r} bytes")
            name = name[:MAX_STREAM_NAME]

        header = self.stream_header(sound, file, original)
        if header is None:
            return None

        return StreamEntry(name, header)

    def original_stream(self, file: SoundFile) -> StreamEntry | None:
        listed = self.layout.streams
        for at, each in enumerate(self.layout.stream_files):
            if each is file and listed is not None and at < len(listed.streams):
                return listed.streams[at]

        return None

    def stream_header(self, sound: Sound, file: SoundFile, original: StreamEntry | None) -> afc.AfcHeader | None:
        data: Buffer | None = None
        if not file.is_empty:
            data = self.serialized.data(file)
        elif original is not None:
            return original.header
        elif file.external_path is not None:
            found = self.archive.external_files.find(file.external_path)
            data = None if found is None else found.read_bytes()

        if data is None:
            self.fail(sound, f"stream file {file.external_path!r} is missing")
            return None

        try:
            return afc.read(data).header
        except PysarCoreError as error:
            self.fail(sound, f"cannot read AFC stream {file.external_path!r}", cause=error)
            return None

    def init_data(self, table: SoundTable, index: Barc | None, listed: StreamList | None) -> bytes:
        old = self.layout.init_data
        sections: list[AafSection] = []
        kept: dict[Place, Place] = {}
        for section_index, section in enumerate(old.sections):
            entries = self.section_entries(section, table, index, listed)
            for old_index, new_index in entries.kept.items():
                kept[section_index, old_index] = (len(sections), new_index)

            sections.append(AafSection(section.section_id, entries.entries))

        order = [kept[place] for place in old.order or old.places() if place in kept]
        placed = set(order)
        # Preserve the original section alignment. Pikmin 2 uses 0x10 bytes.
        new = Aaf(sections, alignment=old.alignment)
        order += [place for place in new.places() if place not in placed]
        new.order = None if order == list(new.places()) else order
        return aaf.write(new)

    def section_entries(
        self, section: AafSection, table: SoundTable, index: Barc | None, listed: StreamList | None
    ) -> "_Entries":
        section_id = section.section_id
        first = section.entries[0] if section.entries else AafEntry()
        if section_id == aaf.SOUND_TABLE:
            data = sound_table.write(table)
            return _Entries.single(_same(first, data))

        if section_id == aaf.BANKS:
            return self.list_entries(section, self.bank_files(), self.layout.bank_files)

        if section_id == aaf.WAVE_SYSTEMS:
            files = self.system_files()
            return self.list_entries(section, files, self.layout.system_files)

        if section_id == aaf.SEQUENCE_ARCHIVE and index is not None:
            return _Entries.single(_same(first, barc.write(index)))

        if section_id == aaf.STREAM_LIST and listed is not None:
            return _Entries.single(_same(first, stream_list.write(listed)))

        return _Entries(list(section.entries), {at: at for at in range(len(section.entries))})

    def bank_files(self) -> list[SoundFile]:
        found: list[SoundFile] = []
        for bank in self.archive.banks:
            if bank.file is None:
                self.fail(bank, "has no file")
            else:
                found.append(bank.file)

        return found

    def system_files(self) -> list[SoundFile]:
        return [file for file in self.archive.files if file.kind is FileKind.WAVE_SYSTEM]

    def list_entries(
        self, section: AafSection, files: list[SoundFile], read: list[tuple[SoundFile, object]]
    ) -> "_Entries":
        entries: list[AafEntry] = []
        kept: dict[int, int] = {}
        for file in files:
            at = next((at for at, (each, _) in enumerate(read) if each is file), None)
            old = section.entries[at] if at is not None and at < len(section.entries) else None
            snapshot = read[at][1] if at is not None else None
            if (
                old is not None
                and at is not None
                and at not in kept
                and file.matches_snapshot(snapshot, self.serialized)
            ):
                kept[at] = len(entries)
                entries.append(old)
                continue

            data = self.entry_data(section.section_id, file)
            flag = old.flag if old is not None else 0
            if old is not None and at is not None and at not in kept:
                kept[at] = len(entries)

            entries.append(AafEntry(data, flag))

        return _Entries(entries, kept)

    def entry_data(self, section_id: int, file: SoundFile) -> bytes:
        data = self.serialized.data(file)
        if section_id == aaf.BANKS:
            try:
                version = ibnk0.version_of(data)
            except PysarCoreError:
                version = None

            if version != 0:
                self.fail(file, f"expected IBNK version 0, got {version!r}")
        elif not wsys.is_wsys(data):
            self.fail(file, f"expected WSYS data, got signature {bytes(data[:4])!r}")

        return aaf.padded(data)


@dataclass(slots=True)
class _Entries:
    entries: list[AafEntry]
    kept: dict[int, int] = field(default_factory=dict)

    @classmethod
    def single(cls, entry: AafEntry) -> "_Entries":
        return cls([entry], {0: 0})


def _same(old: AafEntry, data: bytes) -> AafEntry:
    if bytes(old.data) == data:
        return old

    return AafEntry(data, old.flag)


def sound_name_of(layout: Layout, sound: Sound) -> str | None:
    return layout.loaded_names.get(id(sound))


_UNPLACED = "is in no category of the sound table. Put sound effects in their SE_<category> set"
_NOT_IN_ENGINE = "sound effect does not play the archive's SE engine"
_NO_BARC = "music differs from the RARC sequence archive. Saving RARC sequences is not supported"
_INDIRECT = "music differs from its indirect BARC table. Saving indirect sequence entries is not supported"
_UNHELD = "sequence data is missing. Open the AAF from its folder with the sequence archive before editing music"
