"""Find the romfs folders a Switch game's files are layered from.

Dumps keep a game's base content, its updates and its add-on content in separate romfs folders. The console mounts
them as one file system. An update's file replaces the base file and add-on content adds files. A mod's romfs goes on
top of everything.

find_layers() discovers those folders next to an opened one. Folders join only when the data ties them to the same
application. Updates carry its program ID in exefs/main.npdm or a folder named after its update title ID. Add-on
content sits in a folder named after one of its add-on title IDs. LayeredFiles merges the layers' files.
"""

import enum
import os
import re
import struct
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

ROMFS = "romfs"
# Program IDs of updates and add-on content follow the application's. Updates set bit 11. Add-on content uses the
# next 0x1000 block.
UPDATE_BIT = 0x800
ADD_ON_BLOCK = 0x1000
APPLICATION_MASK = ~0xFFF
TITLE_ID = re.compile(r"[0-9A-Fa-f]{16}")
NPDM_LIMIT = 65536
# Levels searched below a game folder for other romfs folders, like dlc/<id>/0/romfs.
SEARCH_DEPTH = 4
# Levels searched above an opened content folder for its game folder, like updates/<version> to the game folder.
GAME_FOLDER_LEVELS = 2


class LayerKind(enum.Enum):
    BASE = "base"
    UPDATE = "update"
    ADD_ON = "add-on"
    MOD = "mod"


@dataclass(frozen=True, slots=True)
class Layer:
    """One romfs's copy of the opened folder. The folder may not exist in a mod yet."""

    folder: Path
    kind: LayerKind


def romfs_of(path: Path) -> tuple[Path, PurePosixPath] | None:
    """Split a path into its romfs folder and the path inside it. None outside a romfs.

    The romfs folder itself is inside at ".", which has no parts.
    """
    for parent in (path, *path.parents):
        if parent.name.casefold() == ROMFS:
            return parent, PurePosixPath(path.relative_to(parent).as_posix())
    return None


def mod_folder(root: Path, inside: PurePosixPath) -> Path:
    """Where a mod at root keeps a romfs path. A root named romfs is the romfs itself."""
    romfs = root if root.name.casefold() == ROMFS else root / ROMFS
    return romfs.joinpath(*inside.parts)


def find_layers(folder: Path) -> list[Layer]:
    """List the folders the console layers into folder's place, oldest first.

    The opened folder is the base unless another folder is an older layer of the same application. Without a
    program ID the folder is its only layer.
    """
    split = romfs_of(folder)
    if split is None:
        return [Layer(folder, LayerKind.BASE)]

    romfs, inside = split
    content = romfs.parent
    program = _program_id(content)
    if program is None:
        return [Layer(folder, LayerKind.BASE)]

    found = {romfs: LayerKind.BASE}
    game = content.parent
    # A numbered content folder like updates/<version> sits one level deeper than base/.
    levels = GAME_FOLDER_LEVELS if content.name.isdecimal() else 1
    for game in [content.parent, *content.parent.parents][:levels]:
        for other in _romfs_folders(game):
            kind = _kind(other.parent, game, program)
            if kind is not None:
                found.setdefault(other, kind)
        if len(found) > 1:
            break

    def order(item: tuple[Path, LayerKind]) -> tuple[bool, int, str]:
        # Dumps name update folders by version number. Among unnumbered folders the opened one comes first.
        numbers = [int(part) for part in item[0].parent.relative_to(game).parts if part.isdecimal()]
        version = max(numbers) if numbers else -1 if item[0] == romfs else 0
        return item[1] is LayerKind.ADD_ON, version, str(item[0])

    contents = sorted(found.items(), key=order)
    # The oldest full layer is the base, whichever one was opened.
    kinds = [
        LayerKind.ADD_ON if kind is LayerKind.ADD_ON else LayerKind.UPDATE if index else LayerKind.BASE
        for index, (_, kind) in enumerate(contents)
    ]
    layers = [Layer(each.joinpath(*inside.parts), kind) for (each, _), kind in zip(contents, kinds, strict=True)]
    return [layer for layer in layers if layer.folder.is_dir() or layer.folder == folder]


def _romfs_folders(game: Path) -> Iterator[Path]:
    for top, folders, _ in os.walk(game):
        depth = len(Path(top).relative_to(game).parts)
        if Path(top).name.casefold() == ROMFS:
            folders.clear()
            yield Path(top)
        elif depth >= SEARCH_DEPTH:
            folders.clear()
        else:
            folders[:] = sorted(name for name in folders if not name.startswith("."))


def _kind(content: Path, game: Path, program: int) -> LayerKind | None:
    ids = {int(part, 16) for part in content.relative_to(game).parts if TITLE_ID.fullmatch(part)}
    own = _npdm_program(content)
    if own is not None:
        return LayerKind.UPDATE if own == program else None
    if program | UPDATE_BIT in ids:
        return LayerKind.UPDATE
    add_ons = program & APPLICATION_MASK & ~UPDATE_BIT
    if any(each & APPLICATION_MASK == add_ons + ADD_ON_BLOCK for each in ids):
        return LayerKind.ADD_ON
    return None


def _program_id(content: Path) -> int | None:
    own = _npdm_program(content)
    if own is not None:
        return own
    for part in (content.name, content.parent.name):
        if TITLE_ID.fullmatch(part):
            return int(part, 16)
    return None


def _npdm_program(content: Path) -> int | None:
    """Read the program ID from exefs/main.npdm's ACI0 section, None if there's none."""
    try:
        with (content / "exefs" / "main.npdm").open("rb") as file:
            data = file.read(NPDM_LIMIT)
    except OSError:
        return None
    if len(data) < 0x78 or data[:4] != b"META":
        return None
    offset, size = struct.unpack_from("<II", data, 0x70)
    if offset < 0x80 or size < 0x18 or offset + size > len(data) or data[offset : offset + 4] != b"ACI0":
        return None
    program: int = struct.unpack_from("<Q", data, offset + 0x10)[0]
    return program


class LayeredFiles:
    """The files of several layers by path relative to the layers' folder. Later layers win.

    Paths use forward slashes and keep their spelling. Hidden files are left out.

    Without scan, the folders aren't listed. Each file is looked up when asked for, which suits a single opened file
    in a large folder. Iterating then gives only the files found so far.
    """

    def __init__(self, layers: Iterable[Layer], *, scan: bool = True) -> None:
        self.layers = list(layers)
        self.scan = scan
        self._files: dict[str, tuple[int, Path] | None] = {}
        if scan:
            for index, layer in enumerate(self.layers):
                for relative, path in _files_in(layer.folder):
                    self._files[relative] = index, path

    def __iter__(self) -> Iterator[str]:
        found = (relative for relative, where in self._files.items() if where is not None)
        return iter(sorted(found, key=lambda relative: relative.split("/")))

    def __contains__(self, relative: str) -> bool:
        return self._find(relative) is not None

    def path(self, relative: str) -> Path | None:
        found = self._find(relative)
        return None if found is None else found[1]

    def layer(self, relative: str) -> Layer | None:
        found = self._find(relative)
        return None if found is None else self.layers[found[0]]

    def _find(self, relative: str) -> tuple[int, Path] | None:
        if self.scan or relative in self._files:
            return self._files.get(relative)
        found = None
        if not any(part.startswith(".") for part in relative.split("/")):
            for index in reversed(range(len(self.layers))):
                path = self.layers[index].folder.joinpath(*relative.split("/"))
                if path.is_file():
                    found = index, path
                    break
        self._files[relative] = found
        return found

    def below(self, relative: str, kind: LayerKind) -> Path | None:
        """Find the newest copy of a file outside layers of kind, like the game's own copy under a mod."""
        for layer in reversed(self.layers):
            if layer.kind is not kind:
                path = layer.folder / relative
                if path.is_file():
                    return path
        return None


def _files_in(folder: Path) -> Iterator[tuple[str, Path]]:
    if not folder.is_dir():
        return
    start = len(str(folder)) + 1
    for top, folders, files in os.walk(folder):
        folders[:] = [name for name in folders if not name.startswith(".")]
        inside = top[start:].replace(os.sep, "/")
        for name in files:
            if not name.startswith("."):
                yield f"{inside}/{name}" if inside else name, Path(top, name)
