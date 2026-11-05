"""Preserve opaque fields in JAudio2 table-item records.

New sounds inherit a record of the same kind from their group or section. Only editable fields are replaced before the
table is written.
"""

from collections.abc import Iterable
from dataclasses import replace

from pysar_core.formats.jaudio import bst
from pysar_core.model.items import Sound, SoundSet
from pysar_core.model.jaudio2.layout import Layout, Section

U32_MAX = 0xFFFFFFFF


def uses_items(layout: Layout, section: Section) -> bool:
    sounds = {id(sound) for each in section.sets for sound in each.sounds}
    records = (record for sound, record in layout.records.items() if id(sound) in sounds)
    return any(isinstance(record, bst.TableItem) for record in records)


def template(layout: Layout, sound: Sound, sound_set: SoundSet, section: Section, kind: int) -> bst.TableItem:
    own = layout.records.get(sound)
    if isinstance(own, bst.TableItem) and bst.kind_of(own) == kind:
        return own

    for sounds in (sound_set.sounds, _sounds_of(section.sets)):
        found = _last_of_kind(layout, sounds, kind)
        if found is not None:
            return found

    item_type = kind << bst.KIND_SHIFT
    size = bst.ITEM_SIZES.get(item_type, bst.ITEM_FIELDS_SIZE)
    return bst.TableItem(item_type, rest=bytes(size - bst.ITEM_FIELDS_SIZE))


def stored_item(record: bst.TableItem, priority: int, volume: int, switches: int) -> bst.TableItem:
    if bst.kind_of(record) == bst.KIND_EFFECT:
        return replace(record, priority_2=priority, volume=volume, sw_bit=switches)

    return replace(record, priority=priority, volume=volume, sw_bit=switches)


def _sounds_of(sets: Iterable[SoundSet]) -> list[Sound]:
    return [sound for each in sets for sound in each.sounds]


def _last_of_kind(layout: Layout, sounds: Iterable[Sound], kind: int) -> bst.TableItem | None:
    found = None
    for sound in sounds:
        record = layout.records.get(sound)
        if isinstance(record, bst.TableItem) and bst.kind_of(record) == kind:
            found = record

    return found
