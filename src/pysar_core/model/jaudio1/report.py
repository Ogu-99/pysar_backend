"""Describe the JAudio1 layout discovered when an archive was opened.

loaded_facts() supplies inspection labels for the detected game and its archive sections. These facts describe loaded
metadata rather than predicting how edited data will be laid out.
"""

from collections import Counter
from typing import TYPE_CHECKING

from pysar_core.errors import PysarCoreError
from pysar_core.formats.jaudio import aaf, ibnk0
from pysar_core.model.jaudio1.layout import Layout, layout_of
from pysar_core.model.jaudio1.sequences import dialect_of

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

SECTION_NAMES = {
    aaf.SOUND_TABLE: "sound table",
    aaf.BANKS: "banks",
    aaf.WAVE_SYSTEMS: "wave systems",
    aaf.SEQUENCE_ARCHIVE: "sequence archive",
    aaf.STREAM_LIST: "stream list",
    aaf.SOUND_SCENES: "sound scenes",
    aaf.FX_SCENES: "effect scenes",
    aaf.GAME_DATA: "game data",
}
LOADS = {aaf.LOAD_AT_INIT: "at start", aaf.LOAD_AFTER_SE: "after the SE engine", aaf.LOAD_BY_SCENE: "by scene"}


def loaded_facts(archive: "SoundArchive") -> list[tuple[str, str]]:
    """Return display labels describing the loaded archive rather than pending edits."""
    layout = layout_of(archive)
    if layout is None:
        return []

    header = layout.table.header
    formats = (header.se_info_format, header.sequence_info_format, header.stream_info_format)
    facts = [
        ("Game", layout.game.name),
        ("Platform", archive.platform.value),
        ("AAF sections", _sections(layout)),
        ("AAF data", f"at multiples of 0x{layout.init_data.alignment:X}"),
        ("Sound table", f"version {header.version}, record formats {'/'.join(map(str, formats))}"),
    ]
    versions = _bank_versions(layout)
    if versions:
        facts.append(("Bank versions", versions))

    loads = _wave_systems(layout)
    if loads:
        facts.append(("Wave systems", loads))

    if layout.streams is not None:
        kind = "names only" if layout.streams.named else "names and headers"
        facts.append(("Stream list", f"{len(layout.streams.streams)} streams, {kind}"))

    facts.append(("Sequences", _sequences(layout)))
    facts.append(("Sequence dialect", dialect_of(layout).name))
    engine = layout.engine
    if engine is not None and engine.external_path is not None:
        facts.append(("SE engine", engine.external_path))

    if layout.names_path is not None:
        facts.append(("Names", layout.names_path))

    return facts


def _sections(layout: Layout) -> str:
    parts = []
    for section in layout.init_data.sections:
        name = SECTION_NAMES.get(section.section_id, f"section {section.section_id}")
        count = len(section.entries)
        parts.append(f"{name} x{count}" if count > 1 else name)

    return ", ".join(parts)


def _bank_versions(layout: Layout) -> str:
    counts: Counter[int] = Counter()
    for entry in layout.init_data.entries(aaf.BANKS):
        try:
            counts[ibnk0.version_of(entry.data)] += 1
        except PysarCoreError:
            continue

    return ", ".join(f"IBNK {version} x{count}" for version, count in sorted(counts.items()))


def _wave_systems(layout: Layout) -> str:
    entries = layout.init_data.entries(aaf.WAVE_SYSTEMS)
    counts = Counter(LOADS.get(entry.flag, f"flag {entry.flag}") for entry in entries)
    return ", ".join(f"{count} {how}" for how, count in counts.items())


def _sequences(layout: Layout) -> str:
    where = layout.sequence_archive or "nowhere"
    if layout.sequence_index is None:
        return f"{where}, without a BARC"

    return f"{where}, indexed by the AAF's BARC"
