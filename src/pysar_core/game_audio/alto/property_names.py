"""Name BGM catalog properties from the game's parameter archives.

The BGM catalog stores each property by the MurmurHash3 (32-bit, seed 0) of its name only. Some games ship parameter
archives (*.alsarc, SARCs of BYML parameter files) whose entries spell property names in keys ending in
"PropertyName", like Donkey Kong Bananza's BgmPropertyTable. property_names() hashes every such name it finds in a
Sound folder, and named() puts them on a catalog. Properties no file names keep None.

    >>> catalog = named(read_bgm(data), property_names(sound))
"""

import struct
from dataclasses import replace
from pathlib import Path

from pysar_core.errors import PysarCoreError
from pysar_core.filesystem import is_system_file
from pysar_core.formats import byml, sarc, zstd
from pysar_core.game_audio.alto.catalog import Catalog, Property

ARCHIVE_SUFFIX = ".alsarc"


def murmur3(data: bytes, seed: int = 0) -> int:
    """MurmurHash3 x86 32-bit."""
    c1, c2 = 0xCC9E2D51, 0x1B873593
    value = seed
    whole = len(data) // 4
    for (block,) in struct.iter_unpack("<I", data[: whole * 4]):
        block = (block * c1) & 0xFFFFFFFF
        block = ((block << 15) | (block >> 17)) & 0xFFFFFFFF
        value ^= (block * c2) & 0xFFFFFFFF
        value = ((value << 13) | (value >> 19)) & 0xFFFFFFFF
        value = (value * 5 + 0xE6546B64) & 0xFFFFFFFF
    tail = data[whole * 4 :]
    if tail:
        block = int.from_bytes(tail, "little")
        block = (block * c1) & 0xFFFFFFFF
        block = ((block << 15) | (block >> 17)) & 0xFFFFFFFF
        value ^= (block * c2) & 0xFFFFFFFF
    value ^= len(data)
    value ^= value >> 16
    value = (value * 0x85EBCA6B) & 0xFFFFFFFF
    value ^= value >> 13
    value = (value * 0xC2B2AE35) & 0xFFFFFFFF
    return value ^ (value >> 16)


def property_names(sound: Path) -> dict[int, str]:
    """Map name hashes to the property names spelled in a Sound folder's parameter archives.

    Archives that fail to read are skipped. A Sound folder without any gives an empty map.
    """
    names: set[str] = set()
    for path in sorted(sound.glob(f"*{ARCHIVE_SUFFIX}*")):
        if is_system_file(path.name):
            continue
        try:
            data = path.read_bytes()
            if zstd.is_zstd(data):
                data = zstd.decompress(data)
            for file in sarc.read(data).files:
                _collect(byml.read(file.data).root, names)
        except (PysarCoreError, OSError):
            continue
    return {murmur3(name.encode("utf-8")): name for name in names}


def named(catalog: Catalog, names: dict[int, str]) -> Catalog:
    """Return the catalog with the names of its properties that names knows."""
    if not names:
        return catalog

    def name(properties: tuple[Property, ...]) -> tuple[Property, ...]:
        return tuple(replace(item, name=names.get(item.name_hash, item.name)) for item in properties)

    events = {key: replace(event, properties=name(event.properties)) for key, event in catalog.events.items()}
    return replace(catalog, events=events, global_properties=name(catalog.global_properties))


def _collect(value: byml.Value, names: set[str]) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key.endswith("PropertyName") and isinstance(item, str) and item:
                names.add(item)
            else:
                _collect(item, names)
    elif isinstance(value, list):
        for item in value:
            _collect(item, names)
