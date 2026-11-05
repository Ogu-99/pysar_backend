"""Translate Nitro group load requests between binary records and model references.

load_of() resolves item numbers and recognized load flags. group_item_of() writes those fields back. Unknown fields are
kept separately in the archive layout so unchanged requests retain their original representation.
"""

from collections.abc import Callable

from pysar_core.formats.nitro.sdat import (
    GROUP_ITEM_BANK,
    GROUP_ITEM_SEQ,
    GROUP_ITEM_SEQ_ARC,
    GROUP_ITEM_WAVE_ARC,
    LOAD_BANK,
    LOAD_SEQ,
    LOAD_SEQ_ARC,
    LOAD_WAVE,
    GroupItem,
)
from pysar_core.formats.nw.grp import LoadFlag
from pysar_core.model.files import WaveArchive
from pysar_core.model.items import Bank, GroupLoad, SequenceSound, SoundSet

TABLES = {
    GROUP_ITEM_SEQ: "sequences",
    GROUP_ITEM_SEQ_ARC: "sequence_archives",
    GROUP_ITEM_BANK: "banks",
    GROUP_ITEM_WAVE_ARC: "wave_archives",
}
KINDS: dict[type, int] = {
    SequenceSound: GROUP_ITEM_SEQ,
    SoundSet: GROUP_ITEM_SEQ_ARC,
    Bank: GROUP_ITEM_BANK,
    WaveArchive: GROUP_ITEM_WAVE_ARC,
}

PARTS = {
    GROUP_ITEM_SEQ: {LOAD_SEQ: LoadFlag.SEQ, LOAD_BANK: LoadFlag.BANK, LOAD_WAVE: LoadFlag.WARC},
    GROUP_ITEM_SEQ_ARC: {LOAD_SEQ_ARC: LoadFlag.SEQ},
    GROUP_ITEM_BANK: {LOAD_BANK: LoadFlag.BANK, LOAD_WAVE: LoadFlag.WARC},
    GROUP_ITEM_WAVE_ARC: {LOAD_WAVE: LoadFlag.WARC},
}

ItemLookup = Callable[[str, int], object | None]


def load_of(item: GroupItem, lookup_item: ItemLookup) -> GroupLoad:
    """Resolve a group record. Unknown item kinds remain empty loads for preservation in the layout."""
    table = TABLES.get(item.type)
    found = None if table is None else lookup_item(table, item.index)
    parts = LoadFlag(0)
    for flag, part in PARTS.get(item.type, {}).items():
        if item.load_flag & flag:
            parts |= part

    load = GroupLoad(None, parts)
    if isinstance(found, SequenceSound | SoundSet | Bank | WaveArchive):
        load.item = found

    return load


def kind_of(item: object) -> int | None:
    for kind, group_item in KINDS.items():
        if isinstance(item, kind):
            return group_item

    return None


def group_item_of(load: GroupLoad, number: int) -> GroupItem | None:
    """Encode recognized flags or return None when the item has no Nitro group representation."""
    kind = kind_of(load.item)
    if kind is None:
        return None

    flags = 0
    for flag, part in PARTS[kind].items():
        if load.parts & part:
            flags |= flag

    return GroupItem(type=kind, load_flag=flags, index=number)
