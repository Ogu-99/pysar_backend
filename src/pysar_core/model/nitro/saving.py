"""Serialize model items as an SDAT while preserving its loaded layout.

save_parts() validates the archive and writes its tables, names and files.
Unchanged embedded files retain their bytes. Layout metadata preserves
unused table entries, nonstandard FAT order, alignment and padded sizes.
The memory estimator uses saved() to inspect sizes before byte layout.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from pysar_core.binary import Parts
from pysar_core.errors import WriteError
from pysar_core.formats.nitro import sdat
from pysar_core.formats.nitro.sdat import (
    NO_CHANNEL,
    NO_WAVE_ARC,
    STRM_FORCE_STEREO,
    WAVE_ARC_SINGLE_LOAD,
    BankInfo,
    GroupInfo,
    GroupItem,
    PlayerInfo,
    SeqArcInfo,
    SeqArcSymbol,
    SeqInfo,
    StrmInfo,
    StrmPlayerInfo,
    Symbols,
    WaveArcInfo,
)
from pysar_core.model.files import Serialized, StoredFile, WaveArchive
from pysar_core.model.items import (
    Bank,
    Group,
    Player,
    SequenceSound,
    SoundSet,
    StreamSound,
    describe,
)
from pysar_core.model.nitro.groups import group_item_of
from pysar_core.model.nitro.sequences import (
    archive_file,
    sequence_archive,
    sequence_param,
)
from pysar_core.model.nitro.storing import CHANNELS, WAVE_ARCHIVE_SLOTS, unstorable
from pysar_core.model.nitro.tables import Tables
from pysar_core.model.wave_archive_numbers import bank_slots

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


@dataclass(frozen=True, slots=True)
class Saved:
    sdat: sdat.Sdat
    # Keys identify StoredFiles or fileless sequence-archive SoundSets.
    file_ids: dict[int, int]
    tables: Tables


def save_parts(archive: "SoundArchive", *, reuse_file_block: bool = True) -> Parts:
    stored = saved(archive).sdat
    return Parts([*sdat.write_parts(stored).parts, archive.trailer])


def saved(archive: "SoundArchive") -> Saved:
    archive.check_storable()
    problem = next(unstorable(archive), None)
    if problem is not None:
        item, message = problem
        raise WriteError(f"cannot save {describe(item)}: {message}")

    saver = _Saver(archive)
    return Saved(saver.sdat(), saver.file_ids, saver.tables)


class _Saver:
    def __init__(self, archive: "SoundArchive") -> None:
        self.archive = archive
        self.tables = Tables(archive)
        self.layout = self.tables.layout
        self.serialized = Serialized()
        self.file_ids: dict[int, int] = {}
        self.files: list[bytes | memoryview] = []
        self.archive_sets: dict[int, list[SoundSet]] = {}
        for sound_set in archive.sound_sets:
            file = archive_file(sound_set) or sound_set
            self.archive_sets.setdefault(id(file), []).append(sound_set)

    def sdat(self) -> sdat.Sdat:
        self.lay_out_files()
        tables = self.tables.tables
        return sdat.Sdat(
            sequences=[self.sequence(each) for each in tables["sequences"]],
            sequence_archives=[
                self.sequence_archive(each) for each in tables["sequence_archives"]
            ],
            banks=[self.bank(each) for each in tables["banks"]],
            wave_archives=[self.wave_archive(each) for each in tables["wave_archives"]],
            players=[self.player(each) for each in tables["players"]],
            groups=[self.group(each) for each in tables["groups"]],
            stream_players=[
                self.stream_player(each) for each in tables["stream_players"]
            ],
            streams=[self.stream(each) for each in tables["streams"]],
            files=self.files,
            symbols=None if self.archive.names_left_out else self.symbols(),
            version=self.archive.version,
            file_alignment=self.layout.file_alignment,
            padded_sizes=self.layout.padded_sizes,
        )

    def lay_out_files(self) -> None:
        tables = self.tables.tables
        first_used: list[object] = [
            each.file for each in tables["sequences"] if isinstance(each, SequenceSound)
        ]
        first_used += [
            archive_file(each) or each
            for each in tables["sequence_archives"]
            if isinstance(each, SoundSet)
        ]
        first_used += [each.file for each in tables["banks"] if isinstance(each, Bank)]
        first_used += [each for each in tables["wave_archives"] if each is not None]
        first_used += [
            each.file for each in tables["streams"] if isinstance(each, StreamSound)
        ]

        order = self.layout.file_order or []
        present = {id(each) for each in [*self.archive.files, *first_used]}
        for each in [
            *(file for file in order if id(file) in present),
            *first_used,
            *self.archive.files,
        ]:
            if each is not None and id(each) not in self.file_ids:
                self.file_ids[id(each)] = len(self.files)
                self.files.append(self.file_data(each))

    def file_data(self, file: object) -> bytes | memoryview:
        sets = self.archive_sets.get(id(file))
        if sets:
            data = [
                sequence_archive(self.archive, each, self.tables, self.serialized)
                for each in sets
            ]
            if any(bytes(each) != bytes(data[0]) for each in data[1:]):
                raise WriteError(
                    f"cannot save {describe(file)}: its sound sets produce "
                    "different sequence-archive data"
                )

            return data[0]

        if not isinstance(file, StoredFile):
            raise WriteError(f"expected a stored file, got {describe(file)}")

        if file.is_empty:
            raise WriteError(f"cannot save {describe(file)}: DS files need data")

        return self.serialized.data(file)

    def file_id(self, file: object, user: object) -> int:
        found = self.file_ids.get(id(file))
        if found is None:
            raise WriteError(f"cannot save {describe(user)}: no file was assigned")

        return found

    def sequence(self, sound: object) -> SeqInfo | None:
        if not isinstance(sound, SequenceSound):
            return None

        param = sequence_param(sound, self.tables)
        return SeqInfo(self.file_id(sound.file, sound), param)

    def sequence_archive(self, sound_set: object) -> SeqArcInfo | None:
        if not isinstance(sound_set, SoundSet):
            return None

        file = archive_file(sound_set) or sound_set
        return SeqArcInfo(self.file_id(file, sound_set))

    def bank(self, bank: object) -> BankInfo | None:
        if not isinstance(bank, Bank):
            return None

        numbers = [NO_WAVE_ARC] * WAVE_ARCHIVE_SLOTS
        pairs = zip(bank_slots(bank), bank.wave_archives, strict=True)
        for slot, wave_archive in pairs:
            numbers[slot] = self.tables.number(wave_archive, bank)

        return BankInfo(self.file_id(bank.file, bank), tuple(numbers))

    def wave_archive(self, wave_archive: object) -> WaveArcInfo | None:
        if not isinstance(wave_archive, WaveArchive):
            return None

        flags = self.layout.unknown_flags.get(wave_archive, 0)
        if wave_archive.load_individually:
            flags |= WAVE_ARC_SINGLE_LOAD

        return WaveArcInfo(self.file_id(wave_archive, wave_archive), flags)

    def player(self, player: object) -> PlayerInfo | None:
        if not isinstance(player, Player):
            return None

        return PlayerInfo(
            seq_max=player.playable_sound_count,
            alloc_ch_bit_flag=player.channel_flags,
            heap_size=player.heap_size,
        )

    def stream_player(self, player: object) -> StrmPlayerInfo | None:
        if not isinstance(player, Player) or player.stream_channels is None:
            return None

        channels = tuple(player.stream_channels)
        unused = self.layout.unused_channels.get(player, ())
        slots = list((NO_CHANNEL,) * (CHANNELS - len(unused)) + unused)
        slots[: len(channels)] = channels
        return StrmPlayerInfo(len(channels), tuple(slots))

    def stream(self, sound: object) -> StrmInfo | None:
        if not isinstance(sound, StreamSound):
            return None

        flags = self.layout.unknown_flags.get(sound, 0)
        if sound.force_stereo:
            flags |= STRM_FORCE_STEREO

        if sound.player is None:
            raise WriteError(f"cannot save {describe(sound)}: no player was assigned")

        return StrmInfo(
            file_id=self.file_id(sound.file, sound),
            volume=sound.volume,
            player_prio=sound.player_priority,
            player_no=self.tables.number(sound.player, sound),
            flags=flags,
        )

    def group(self, group: object) -> GroupInfo | None:
        if not isinstance(group, Group):
            return None

        items = []
        for load in group.loads:
            number = None
            if load.item is not None:
                number = self.tables.number(load.item, group)

            loaded = self.layout.group_items.get(load)
            if loaded is not None and loaded[:2] == (load.item, load.parts):
                raw = loaded[2]
                index = raw.index if number is None else number
                item: GroupItem | None = GroupItem(
                    type=raw.type, load_flag=raw.load_flag, index=index
                )
            else:
                item = None if number is None else group_item_of(load, number)

            if item is None:
                raise WriteError(
                    f"cannot save {describe(group)}: unsupported load of "
                    f"{describe(load.item)} with flags {int(load.parts):#x}"
                )

            items.append(item)

        return GroupInfo(items)

    def symbols(self) -> Symbols:
        tables = self.tables.tables
        names = {name: self.names(name, table) for name, table in tables.items()}
        archive_names = names["sequence_archives"]
        archive_table = tables["sequence_archives"]
        sequence_names = [self.sequence_names(each) for each in archive_table]
        sequence_names += self.layout.extra_sequence_names
        sequence_archives = [
            SeqArcSymbol(name, sequence_names[index])
            for index, name in enumerate(archive_names)
        ]
        return Symbols(
            sequences=names["sequences"],
            sequence_archives=sequence_archives,
            banks=names["banks"],
            wave_archives=names["wave_archives"],
            players=names["players"],
            groups=names["groups"],
            stream_players=names["stream_players"],
            streams=names["streams"],
        )

    def names(self, key: object, items: list[object | None]) -> list[str | None]:
        names = [self.name(item) for item in items]
        recorded = self.layout.names.get(key)
        return names if recorded is None else recorded.stored(names)

    def sequence_names(self, sound_set: object) -> list[str | None] | None:
        if not isinstance(sound_set, SoundSet):
            return None

        sounds: list[object | None] = list(self.tables.sequence_archive(sound_set))
        names = self.names(sound_set, sounds)
        unnamed = sound_set in self.layout.unnamed_sequences
        return None if unnamed and not any(names) else names

    def name(self, item: object) -> str | None:
        name: str | None = getattr(item, "name", None)
        if item is None or self.layout.made_up_names.get(item) == name:
            return None

        return name
