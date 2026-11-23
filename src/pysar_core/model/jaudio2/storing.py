"""Validate JAudio2 model items and build their sound tables.

The table builder preserves loaded record variants and reports settings the format cannot represent. Saving consumes the
resulting tables and resource IDs.
"""

from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from pysar_core.binary import BinaryReader
from pysar_core.errors import PysarCoreError, UnsupportedError, WriteError
from pysar_core.formats import FileKind
from pysar_core.formats.jaudio import bsc, bst, bstn, strm
from pysar_core.model.edit_checks import contains
from pysar_core.model.external_files import path_parts
from pysar_core.model.files import Serialized, SoundFile
from pysar_core.model.items import Player, SequenceSound, Sound, SoundSet, StreamSound, describe
from pysar_core.model.jaudio2 import table_items
from pysar_core.model.jaudio2.layout import Layout, Section, layout_of
from pysar_core.model.jaudio2.sequence_archive import sequence_ids
from pysar_core.platform import ByteOrder

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

BYTE_MAX = 0xFF
U16_MAX = 0xFFFF
INDEX_MASK = 0xFFFF
# Stream paths include the disc audio folder even though companion paths are relative to it.
AUDIO_FOLDER = "AudioRes"
# channel_ctrl uses two bits per channel. An unpaired final channel stays centered.
PAIR_PANS = (0b10, 0b11)
LONE_PAN = 0b00
PAN_BITS = 2
STEREO = 2
NOT_LOADED = "cannot save JAudio2 without its loaded archive layout"

# Validation joins each message to the description of its item.
Problem = tuple[object, str]


@dataclass(slots=True)
class StoredTable:
    table: bst.Bst
    names: bstn.Bstn
    sounds: list[Sound] = field(default_factory=list)
    players: list[Player] = field(default_factory=list)
    # Group order must match the SE collection. None means there is no effects section.
    effects: list[list[int]] | None = None
    collection: SoundFile | None = None
    stream_files: list[str] | None = None
    # Keys are file identities. Values are sound IDs for embedded BMS commands.
    music_ids: dict[int, list[int]] = field(default_factory=dict)


def stored_table(archive: "SoundArchive") -> StoredTable:
    storing = _TableBuilder(archive)
    stored = storing.build()
    if storing.problems:
        item, message = storing.problems[0]
        raise WriteError(f"cannot save {describe(item)}: {message}")

    return stored


def unstorable(archive: "SoundArchive") -> Iterator[Problem]:
    if layout_of(archive) is None:
        yield archive, f"has no sound table to save: {NOT_LOADED}"
        return

    from pysar_core.model.jaudio2.saving import check_tables

    storing = _TableBuilder(archive)
    try:
        check_tables(storing.layout)
        storing.build()
    except (PysarCoreError, ValueError) as error:
        yield archive, f"can't be saved: {error}"
        return

    yield from storing.problems


def default_channel_control(channels: int) -> int:
    control = 0
    for channel in range(channels):
        if channel % 2 == 0 and channel + 1 == channels:
            pan = LONE_PAN
        else:
            pan = PAIR_PANS[channel % 2]

        control |= pan << (PAN_BITS * channel)

    return control


def stream_path(archive: "SoundArchive", layout: Layout, file: SoundFile) -> str:
    path = file.external_path or ""
    loaded = layout.stream_paths.get(file)
    if loaded is not None and _same_path(loaded, path, layout):
        return loaded

    stored = f"{_audio_folder(layout)}/{'/'.join(path_parts(path))}"
    return stored if layout.stream_table is not None else f"/{stored}"


def effects_section(layout: Layout) -> Section | None:
    return next((section for section in layout.sections if section.effects), None)


class _TableBuilder:
    def __init__(self, archive: "SoundArchive") -> None:
        layout = layout_of(archive)
        if layout is None:
            raise UnsupportedError(NOT_LOADED)

        self.archive = archive
        self.layout = layout
        self.problems: list[Problem] = []
        self.collection = _collection(archive, layout)
        self.ids = sequence_ids(archive)
        self.serialized = Serialized()
        self.sounds = set(map(id, archive.sounds))
        # New sequences without external paths belong inside archives that already embed BMS commands.
        self.static = {id(file) for file in layout.static_sequences.values()}
        if layout.static_sequences:
            self.static |= {
                id(file) for file in archive.files if file.kind is FileKind.SEQUENCE and file.external_path is None
            }
        self.stream_files: list[str] | None = None
        if layout.stream_table is not None:
            self.stream_files = []

        # uses_items() looks through every record. Asked once per sound, Galaxy 2's table took ~5 s to build.
        self._uses_items: dict[int, bool] = {}

        self.music_ids: dict[int, list[int]] = {}
        self.stored_sounds: list[Sound] = []
        self.stored_players: list[Player] = []

    def problem(self, item: object, message: str) -> None:
        self.problems.append((item, message))

    def build(self) -> StoredTable:
        archive, layout = self.archive, self.layout
        sets = {id(each) for section in layout.sections for each in section.sets}
        for sound_set in archive.sound_sets:
            if id(sound_set) not in sets:
                self.problem(sound_set, "is not an original sound-table group and cannot be added")

        placed = self._placed()
        table, names = bst.Bst(), bstn.Bstn()
        effects: list[list[int]] | None = None
        for section in layout.sections:
            groups = self._groups_of(section)
            table.sections.append(bst.BstSection())
            names.sections.append(bstn.NameSection(section.name))
            for sound_set in groups:
                sounds = placed.get(id(sound_set), [])
                self._store_group(section, sound_set, sounds, table, names)

            categories = [layout.categories[each] for each in groups]
            has_effects = any(
                bst.kind_of(record) == bst.KIND_EFFECT for group in table.sections[-1].groups for record in group.sounds
            )
            self.stored_players.extend(categories if has_effects else categories[:1])
            if section.effects:
                effects = [[getattr(sound, "start_offset", 0) for sound in placed[id(each)]] for each in groups]

        self._check_effects(effects)
        return StoredTable(
            table=table,
            names=names,
            sounds=self.stored_sounds,
            players=self.stored_players,
            effects=effects,
            collection=self.collection,
            stream_files=self.stream_files,
            music_ids=self.music_ids,
        )

    def _groups_of(self, section: Section) -> list[SoundSet]:
        of_section = {id(each) for each in section.sets}
        return [each for each in self.archive.sound_sets if id(each) in of_section]

    def _placed(self) -> dict[int, list[Sound]]:
        placed: dict[int, list[Sound]] = {}
        counts: dict[int, int] = {}
        groups = [each for section in self.layout.sections for each in section.sets]
        sets = [each for each in self.archive.sound_sets if contains(groups, each)]
        for sound_set in sets:
            placed[id(sound_set)] = list(sound_set.sounds)
            for sound in sound_set.sounds:
                counts[id(sound)] = counts.get(id(sound), 0) + 1

        categories = {}
        for sound_set in reversed(sets):
            category = self.layout.categories.get(sound_set)
            if category is not None:
                categories[id(category)] = sound_set

        for sound in self.archive.sounds:
            count = counts.get(id(sound), 0)
            group = categories.get(id(sound.player))
            if count == 0 and group is not None:
                placed[id(group)].append(sound)
            elif count == 0:
                self.problem(sound, "has no sound-table group or player associated with a group")
            elif count > 1:
                self.problem(sound, "is in more than one group of the sound table")

        return placed

    def _store_group(
        self, section: Section, sound_set: SoundSet, placed: list[Sound], table: bst.Bst, names: bstn.Bstn
    ) -> None:
        group = bst.BstGroup()
        named = bstn.NameGroup(self._group_name(sound_set) or "")
        category = self.layout.categories.get(sound_set)
        for sound in placed:
            if id(sound) not in self.sounds:
                self.problem(sound_set, f"contains {describe(sound)} outside the archive")
                continue

            if category is not None and sound.player is not category:
                self.problem(
                    sound,
                    f"plays with {describe(sound.player)} but {describe(sound_set)} requires {describe(category)}",
                )

            place = (len(table.sections) - 1, len(table.sections[-1].groups))
            place_id = place[0] << 24 | place[1] << 16 | len(group.sounds)
            record = self._record(sound, section, sound_set, place_id)
            if record is not None:
                group.sounds.append(record)
                self.stored_sounds.append(sound)
                named.names.append(self._name(sound) or "")

        group.data = self.layout.group_data.get(sound_set)
        table.sections[-1].groups.append(group)
        names.sections[-1].groups.append(named)

    def _group_name(self, sound_set: SoundSet) -> str | None:
        found = self.layout.group_names.get(sound_set)
        if found is not None and sound_set.name == found[0]:
            return found[1]

        return self._name(sound_set)

    def _name(self, item: Sound | SoundSet) -> str | None:
        name = item.name
        if name is None:
            self.problem(item, "has no name for the sound-name table")
            return None

        try:
            name.encode(bstn.NAME_ENCODING)
        except UnicodeEncodeError:
            self.problem(item, f"has non-ASCII name {name!r}")
            return None

        return name

    def _record(self, sound: Sound, section: Section, sound_set: SoundSet, sound_id: int) -> bst.Sound | None:
        before = len(self.problems)
        priority = self._fitting(sound, "player_priority", BYTE_MAX)
        volume = self._fitting(sound, "volume", BYTE_MAX)
        record: bst.Sound | None = None
        uses_items = self._uses_items.get(id(section))
        if uses_items is None:
            uses_items = self._uses_items[id(section)] = table_items.uses_items(self.layout, section)
        if uses_items:
            switches = self._fitting(sound, "game_switches", table_items.U32_MAX)
            record = self._item(sound, section, sound_set, sound_id)
            if record is not None:
                record = table_items.stored_item(record, priority, volume, switches)

            return record if len(self.problems) == before else None

        switches = self._fitting(sound, "game_switches", U16_MAX)
        if section.effects:
            record = self._effect(sound, priority, volume, switches)
        elif isinstance(sound, StreamSound):
            record = self._stream(sound, priority, volume)
        elif isinstance(sound, SequenceSound):
            record = self._music(sound, priority, volume, switches)
        else:
            self.problem(sound, f"has unsupported JAudio2 sound type {type(sound).__name__!r}")

        return record if len(self.problems) == before else None

    def _effect(self, sound: Sound, priority: int, volume: int, switches: int) -> bst.SeSound | None:
        collection = self.collection
        if not isinstance(sound, SequenceSound) or sound.file is None:
            self.problem(sound, "must play the SE collection as a sequence sound in this effects group")
            return None

        if sound.file is not collection:
            self.problem(sound, "must play the shared SE collection instead of its own file")

        if sound.chord_table is not None:
            self.problem(sound, f"has chord table {sound.chord_table!r} on a sound effect")

        audible = self._fitting(sound, "audible_switches", U16_MAX)
        return bst.SeSound(priority, volume, audible, switches)

    def _music(self, sound: SequenceSound, priority: int, volume: int, switches: int) -> bst.BgmSound | None:
        file = sound.file
        if file is not None and file is self.collection:
            self.problem(sound, "plays the SE collection outside a sound-effect group")
            return None

        file_id = None if file is None else self.ids.get(id(file))
        if file_id is None or file_id > U16_MAX:
            self.problem(sound, "plays a sequence without a valid 16-bit resource ID in the sequence archive")
            return None

        if sound.start_offset != 0:
            self.problem(sound, f"has music start offset {sound.start_offset!r}, expected 0")

        if sound.audible_switches:
            self.problem(sound, f"has audible switches {sound.audible_switches!r} on music")

        chord = sound.chord_table
        if chord is not None and not 0 <= chord < bst.NO_CHORD:
            self.problem(sound, f"has chord table {chord!r}, expected a value from 0 to {bst.NO_CHORD - 1}")

        chord_id = bst.NO_CHORD if chord is None else chord
        return bst.BgmSound(priority, volume, file_id, chord_id, switches)

    def _stream(self, sound: StreamSound, priority: int, volume: int) -> bst.StreamSound | None:
        file = sound.file
        if file is None or file.external_path is None:
            self.problem(sound, "plays no stream file next to the archive")
            return None

        if sound.game_switches:
            self.problem(sound, f"has game switches {sound.game_switches!r} on a stream")

        control = sound.channel_control
        if control is None:
            control = default_channel_control(self._channels(file))
        elif not 0 <= control <= U16_MAX:
            self.problem(sound, f"has channel control {control!r}, expected a value from 0 to {U16_MAX}")

        path = stream_path(self.archive, self.layout, file)
        try:
            path.encode(bst.PATH_ENCODING)
        except UnicodeEncodeError:
            self.problem(sound, f"has non-ASCII stream path {path!r}")
            return None

        return bst.StreamSound(priority, volume, control, path)

    def _item(self, sound: Sound, section: Section, sound_set: SoundSet, sound_id: int) -> bst.TableItem | None:
        if isinstance(sound, SequenceSound):
            if sound.chord_table is not None:
                self.problem(sound, f"has chord table {sound.chord_table!r} unsupported by this table-item record")
                return None

            if sound.audible_switches:
                self.problem(
                    sound, f"has audible switches {sound.audible_switches!r} unsupported by this table-item record"
                )
                return None

        elif isinstance(sound, StreamSound) and sound.channel_control is not None:
            self.problem(sound, f"has channel control {sound.channel_control!r} unsupported by this table-item record")
            return None

        if section.effects:
            if self._effect(sound, 0, 0, 0) is None:
                return None

            kind = bst.KIND_EFFECT
        elif isinstance(sound, StreamSound):
            kind = bst.KIND_STREAM
        elif isinstance(sound, SequenceSound):
            kind = bst.KIND_MUSIC
        else:
            self.problem(sound, f"has unsupported JAudio2 sound type {type(sound).__name__!r}")
            return None

        item = table_items.template(self.layout, sound, sound_set, section, kind)
        if kind == bst.KIND_MUSIC:
            assert isinstance(sound, SequenceSound)
            return self._item_music(sound, item, sound_id)

        if kind == bst.KIND_STREAM:
            assert isinstance(sound, StreamSound)
            self._item_stream(sound, sound_id & INDEX_MASK)

        return item

    def _item_music(self, sound: SequenceSound, item: bst.TableItem, sound_id: int) -> bst.TableItem | None:
        file = sound.file
        if file is not None and id(file) in self.static:
            self.music_ids.setdefault(id(file), []).append(sound_id)
            if sound.start_offset != 0:
                self.problem(sound, f"has music start offset {sound.start_offset!r}, expected 0")

            return item

        record = self._music(sound, 0, 0, 0)
        if record is None:
            return None

        return replace(item, seq_resource_id=record.resource_id)

    def _item_stream(self, sound: StreamSound, index: int) -> None:
        file = sound.file
        if file is None or file.external_path is None:
            self.problem(sound, "plays no stream file next to the archive")
            return

        files = self.stream_files
        if files is None:
            self.problem(sound, "needs a BSFT stream-file table for this record type")
            return

        path = stream_path(self.archive, self.layout, file)
        if index < len(files):
            if files[index] != path:
                self.problem(sound, f"has path {path!r} at stream index {index!r} already used by {files[index]!r}")
        else:
            files.append(path)

    def _fitting(self, sound: Sound, name: str, highest: int) -> int:
        value = getattr(sound, name, 0)
        if not isinstance(value, int) or not 0 <= value <= highest:
            setting = name.replace("_", " ")
            self.problem(sound, f"has {setting} {value!r}, expected an integer from 0 to {highest}")
            return 0

        return value

    def _channels(self, file: SoundFile) -> int:
        data: bytes | memoryview | None = None
        if not file.is_empty:
            data = self.serialized.data(file)
        elif file.external_path is not None:
            found = self.archive.external_files.find(file.external_path)
            if found is not None:
                with found.open("rb") as stream:
                    data = stream.read(strm.HEADER_SIZE)

        if data is None or not strm.is_strm(data) or len(data) < strm.HEADER_SIZE:
            return STEREO

        reader = BinaryReader(data, ByteOrder.BIG)
        channels: int = strm.StrmHeader.read(reader, 0).channels
        return channels

    def _check_effects(self, effects: list[list[int]] | None) -> None:
        collection = self.collection
        if effects is None or collection is None:
            return

        try:
            stored = bsc.read(self.serialized.data(collection))
        except PysarCoreError as error:
            self.problem(collection, f"can't be read: {error}")
            return

        if len(effects) != len(stored.groups):
            count = len(stored.groups)
            self.problem(self.archive, f"has {len(effects)!r} effects groups but the SE collection requires {count!r}")

        code_end = bsc.code_end(stored)
        for sound in self.archive.sounds:
            effect = isinstance(sound, SequenceSound) and sound.file is collection
            if effect and not 0 <= getattr(sound, "start_offset", 0) < code_end:
                offset = getattr(sound, "start_offset", 0)
                self.problem(
                    sound, f"has start offset {offset!r} outside the SE collection code ending at {code_end!r}"
                )


def _collection(archive: "SoundArchive", layout: Layout) -> SoundFile | None:
    files = set(map(id, archive.files))
    for command, file in layout.all_commands():
        if command.tag == b"bsc " and isinstance(file, SoundFile):
            return file if id(file) in files else None

    return None


def _audio_folder(layout: Layout) -> str:
    for path in layout.stream_paths.values():
        parts = path_parts(path)
        rooted = path.startswith(("/", "\\")) or layout.stream_table is not None
        if rooted and len(parts) > 1:
            return parts[0]

    return AUDIO_FOLDER


def _same_path(loaded: str, path: str, layout: Layout) -> bool:
    parts = path_parts(loaded)
    rooted = loaded.startswith(("/", "\\")) or layout.stream_table is not None
    if rooted and len(parts) > 1:
        parts = parts[1:]

    now = [part.casefold() for part in path_parts(path)]
    if [part.casefold() for part in parts] == now:
        return True

    # Discovery may relocate a companion by basename. Preserve the original table path in that case.
    return PurePosixPath("/".join(now)).name == parts[-1].casefold() if parts else False
