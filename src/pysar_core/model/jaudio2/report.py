"""Describe the original JAudio2 archive layout.

Archive information panels use loaded_facts() for command counts and binary layout details retained by the family
adapter.
"""

from collections import Counter
from typing import TYPE_CHECKING

from pysar_core.errors import PysarCoreError
from pysar_core.formats.jaudio import bst, ibnk0
from pysar_core.formats.jaudio.common import ALIGNMENT
from pysar_core.model.jaudio2.layout import Layout, layout_of

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


def loaded_facts(archive: "SoundArchive") -> list[tuple[str, str]]:
    layout = layout_of(archive)
    if layout is None:
        return []

    main = Counter(command.tag for command, _ in layout.commands)
    inner = Counter(
        command.tag
        for commands in layout.collections.values()
        for archive_commands in commands
        for command, _ in archive_commands
    )
    commands = ", ".join(_counted(tag, main[tag], inner[tag]) for tag in dict.fromkeys([*main, *inner]))
    facts = [("Game", layout.game.name), ("Platform", archive.platform.value), ("BAA commands", commands)]
    collections = sum(len(each) for each in layout.collections.values())
    if collections:
        facts.append(("BAAs in collections", str(collections)))

    types = _table_types(layout)
    if types:
        facts.append(("Sound table records", types))

    versions = _bank_versions(layout)
    if versions:
        facts.append(("Bank versions", versions))

    facts.append(("File layout", _file_layout(layout)))
    return facts


def _counted(tag: bytes, count: int, inner: int) -> str:
    name = tag.decode("ascii", "replace").strip()
    text = f"{name} x{count}" if count else name
    return f"{text} (+{inner} in collections)" if inner else text


def _table_types(layout: Layout) -> str:
    counts = Counter(bst.type_of(record) for record in layout.records.values())
    return ", ".join(f"0x{kind:02X} x{count}" for kind, count in sorted(counts.items()))


def _bank_versions(layout: Layout) -> str:
    counts: Counter[int] = Counter()
    for command, _ in layout.all_commands():
        if command.tag == b"bnk " and command.data is not None:
            try:
                counts[ibnk0.version_of(command.data)] += 1
            except PysarCoreError:
                continue

    return ", ".join(f"IBNK {version} x{count}" for version, count in sorted(counts.items()))


def _file_layout(layout: Layout) -> str:
    commands = [command for command, _ in layout.all_commands()]
    ranks = [command.rank for command, _ in layout.commands if command.rank is not None]
    ordered = ranks == sorted(ranks)
    text = "in the commands' order" if ordered else "in an order of their own"
    aligned = [command for command in commands if command.aligned]
    if aligned:
        tags = sorted({command.tag.decode("ascii", "replace").strip() for command in aligned})
        text += f"; {', '.join(tags)} at multiples of 0x{ALIGNMENT:X} of the file"

    return text
