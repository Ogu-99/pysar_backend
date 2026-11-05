"""Report JAudio1 resource growth against the files originally loaded.

memory_warnings() compares rebuilt data with recorded file sizes. Game heap budgets are usually unknown. The known
16 MiB ARAM capacity provides a separate limit for waves loaded together.
"""

from typing import TYPE_CHECKING

from pysar_core.errors import PysarCoreError
from pysar_core.formats import FileKind
from pysar_core.formats.jaudio import aaf, wsys
from pysar_core.model.files import Serialized, StoredFile
from pysar_core.model.items import describe
from pysar_core.model.jaudio1.ids import engine_file
from pysar_core.model.jaudio1.layout import Layout, layout_of
from pysar_core.model.jaudio1.saving import build

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

ARAM_SIZE = 16 * 1024 * 1024
_LOADED_AT_ONCE = frozenset({aaf.LOAD_AT_INIT, aaf.LOAD_AFTER_SE})


def memory_warnings(archive: "SoundArchive") -> list[tuple[object, str]]:
    """Report resource growth without treating the original size as a known allocation limit."""
    layout = layout_of(archive)
    if layout is None:
        return []

    found: list[tuple[object, str]] = []
    serialized = Serialized()
    found += _init_data(archive, layout)
    found += _waves(archive, layout, serialized)
    found += _sequences(layout, serialized)
    return found


def _init_data(archive: "SoundArchive", layout: Layout) -> list[tuple[object, str]]:
    try:
        size = len(build(archive).init_data)
    except PysarCoreError:
        # Save validation reports the underlying error.
        return []

    if not layout.opened_size or size <= layout.opened_size:
        return []

    grew = f"grew from 0x{layout.opened_size:X} to 0x{size:X} bytes"
    return [(archive, f"the AAF {grew}. The game may lack main-memory space for it")]


def _waves(archive: "SoundArchive", layout: Layout, serialized: Serialized) -> list[tuple[object, str]]:
    on_disk = layout.on_disk
    if on_disk is None:
        return []

    loaded = _loaded_at_once(archive, layout)
    opened = sum(
        size
        for wave_archive in archive.wave_archives
        if (size := on_disk.sizes.get(id(wave_archive))) is not None and _aw_name(wave_archive) in loaded
    )
    now = sum(
        serialized.size(wave_archive)
        for wave_archive in archive.wave_archives
        if not wave_archive.is_empty and _aw_name(wave_archive) in loaded
    )
    if now <= opened:
        return []

    grew = f"grew from 0x{opened:X} to 0x{now:X} bytes"
    if now > ARAM_SIZE:
        return [(archive, f"waves loaded together {grew}. This exceeds the 16 MiB ARAM capacity")]

    return [(archive, f"waves loaded together {grew}. The game may lack ARAM space for them")]


def _loaded_at_once(archive: "SoundArchive", layout: Layout) -> set[str]:
    flags = [entry.flag for entry in layout.init_data.entries(aaf.WAVE_SYSTEMS)]
    known = {
        id(file): flags[at] if at < len(flags) else aaf.LOAD_AT_INIT for at, (file, _) in enumerate(layout.system_files)
    }
    names: set[str] = set()
    for file in archive.files:
        if file.is_empty or file.kind is not FileKind.WAVE_SYSTEM:
            continue

        if known.get(id(file), aaf.LOAD_AT_INIT) not in _LOADED_AT_ONCE:
            continue

        try:
            system = file.peek_contents()
        except PysarCoreError:
            continue

        if isinstance(system, wsys.Wsys):
            names |= {group.name.casefold() for group in system.groups}

    return names


def _sequences(layout: Layout, serialized: Serialized) -> list[tuple[object, str]]:
    on_disk = layout.on_disk
    if on_disk is None:
        return []

    engine = engine_file(layout)
    files = {id(file) for file in layout.sequence_files.values()}
    sizes = {key: size for key, size in on_disk.sizes.items() if key in files}
    others = (size for key, size in sizes.items() if key != id(engine))
    largest = max(others, default=0)
    found: list[tuple[object, str]] = []
    for file in layout.sequence_files.values():
        if file.is_empty:
            continue

        size = serialized.size(file)
        opened = sizes.get(id(file))
        if file is engine and opened is not None and size > opened:
            grew = f"grew from 0x{opened:X} to 0x{size:X} bytes"
            found.append((file, f"the SE engine {grew}. The game may lack space for it"))
        elif file is not engine and largest and size > largest:
            found.append(
                (file, f"music data in {describe(file)} is {size!r} bytes. The original maximum was {largest!r} bytes")
            )

    return found


def _aw_name(wave_archive: StoredFile) -> str:
    path = wave_archive.external_path or ""
    return path.rsplit("/", 1)[-1].casefold()
