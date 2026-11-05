"""Find JAudio2 item names that cannot survive a save.

Names inferred from companion paths or table structure are checked against the names that reopening the archive would
produce.
"""

from collections.abc import Iterator
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from pysar_core.errors import PysarCoreError
from pysar_core.formats.jaudio import ibnk, wsys
from pysar_core.model.edit_checks import contains
from pysar_core.model.files import Serialized, WaveArchive
from pysar_core.model.items import Bank, Player
from pysar_core.model.jaudio2.layout import Layout, layout_of
from pysar_core.model.jaudio2.loading import made_up_bank_name

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

NOT_STORED = "has an unstored name and reopens as {!r}"


def renamed(archive: "SoundArchive") -> Iterator[tuple[object, str]]:
    layout = layout_of(archive)
    if layout is None:
        return

    named: list[tuple[Player | Bank | WaveArchive, str]] = [
        *_players(archive, layout),
        *_banks(archive),
        *_wave_archives(archive),
    ]
    for item, name in named:
        if item.name != name:
            yield item, NOT_STORED.format(name)


def _players(archive: "SoundArchive", layout: Layout) -> Iterator[tuple[Player, str]]:
    seen: set[int] = set()
    for section in layout.sections:
        for sound_set in section.sets:
            player = layout.categories.get(sound_set)
            if player is None or id(player) in seen:
                continue

            if not contains(archive.players, player):
                continue

            seen.add(id(player))
            if section.effects and sound_set.name is not None:
                yield player, sound_set.name
            elif not section.effects:
                yield player, section.name


def _banks(archive: "SoundArchive") -> Iterator[tuple[Bank, str]]:
    taken: set[str] = set()
    serialized = Serialized()
    for bank in archive.banks:
        system, file = bank.wave_system, bank.file
        try:
            contents = None if system is None else system.peek_contents()
            number = None if file is None else ibnk.bank_number(serialized.data(file))
        except PysarCoreError:
            continue

        if not isinstance(contents, wsys.Wsys) or number is None:
            continue

        groups = [group.name for group in contents.groups]
        name = made_up_bank_name(groups, number, taken)
        taken.add(name)
        yield bank, name


def _wave_archives(archive: "SoundArchive") -> Iterator[tuple[WaveArchive, str]]:
    names: dict[int, str] = {}
    for bank in archive.banks:
        system = bank.wave_system
        try:
            contents = None if system is None else system.peek_contents()
        except PysarCoreError:
            continue

        if not isinstance(contents, wsys.Wsys):
            continue

        for index, wave_archive in enumerate(bank.wave_archives):
            if index < len(contents.groups):
                names.setdefault(id(wave_archive), contents.groups[index].name)

    for wave_archive in archive.wave_archives:
        stored = names.get(id(wave_archive)) or wave_archive.external_path
        if stored:
            yield wave_archive, PurePosixPath(stored).stem
