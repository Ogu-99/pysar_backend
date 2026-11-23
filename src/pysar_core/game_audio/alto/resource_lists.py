"""Keep a game's BARS resource list in step with resources a mod makes larger.

Sound/ResourceListPack/BarslistPack.Product.<version>.byml.zs names the BARS resources each sound set loads. Mario Kart
World's also names every BARS larger than 128 KiB in LargeBars: all 147 retail ones over that size and none below it.
with_large() adds the resources a mod grows past that size. Donkey Kong Bananza keeps LargeBars empty although many of
its resources are larger, and Super Mario Bros. Wonder's list has no LargeBars. Their lists stay as they are.

The list is written again with byml.write(), so it keeps its values and their types but not its byte layout.
"""

import re
from collections.abc import Iterable
from pathlib import Path, PurePosixPath

from pysar_core.formats import byml

FOLDER = PurePosixPath("Sound/ResourceListPack")
LARGE_SIZE = 0x20000
LARGE = "LargeBars"
_LIST = re.compile(r"BarslistPack\.Product\.(\d+)\.byml\.zs", re.IGNORECASE)


def find(romfs_folders: list[Path], mod: Path | None) -> tuple[PurePosixPath, Path] | None:
    """Find the resource list the game reads: its path inside the romfs and the copy to start from.

    The list with the newest version number wins. The mod's copy is used when it has one.

    Args:
        romfs_folders: The game's romfs folders, oldest layer first.
        mod: The mod's romfs folder. None without one.
    """
    names = {}
    for folder in romfs_folders:
        listed = folder.joinpath(*FOLDER.parts)
        if listed.is_dir():
            for path in listed.iterdir():
                found = _LIST.fullmatch(path.name)
                if found is not None:
                    names[path.name] = int(found[1])
    if not names:
        return None
    inside = FOLDER / max(names, key=lambda name: names[name])
    for folder in [*([mod] if mod is not None else []), *reversed(romfs_folders)]:
        path = folder.joinpath(*inside.parts)
        if path.is_file():
            return inside, path
    return None


def with_large(data: bytes, resources: Iterable[str]) -> bytes | None:
    """Return the list with the named BARS files added to LargeBars, None if it needs no change.

    A game whose list has no LargeBars entries doesn't use it, so its list never changes.

    Args:
        resources: BARS file names as the resource folder has them, like "Course.bars.zs".
    """
    document = byml.read(data, typed=True)
    root = document.root
    large = root.get(LARGE) if isinstance(root, dict) else None
    if not isinstance(large, dict) or not large:
        return None
    value = next(iter(large.values()))
    missing = [name for name in (_listed_name(each) for each in resources) if name not in large]
    if not missing:
        return None
    for name in missing:
        large[name] = value
    return byml.write(document)


def _listed_name(resource: str) -> str:
    """The name the list uses, like Course.bars for Course.bars.zs."""
    return resource[: -len(".zs")] if resource.lower().endswith(".zs") else resource
