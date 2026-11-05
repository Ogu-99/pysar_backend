"""Adapt container formats to named member operations.

files_of() returns the adapter used by containers.Container. Each adapter preserves its format's member ordering and
placement rules. Unsupported structural edits raise UnsupportedError. Container validates member existence before
    dispatch.
"""

import enum
from dataclasses import dataclass, field
from typing import Protocol

from pysar_core.binary import Buffer
from pysar_core.errors import EditError, NotFoundError, UnsupportedError, WriteError
from pysar_core.formats import bars, darc, garc, nds, rarc, sarc, yaz0
from pysar_core.formats.bars import Bars
from pysar_core.formats.darc import Darc
from pysar_core.formats.garc import Garc
from pysar_core.formats.nds import Rom
from pysar_core.formats.rarc import Rarc, RarcFile
from pysar_core.formats.sarc import Sarc

SUBFILE_SEPARATOR = "/"


class ContainerKind(enum.Enum):
    SARC = "SARC"
    BARS = "BARS"
    DARC = "darc"
    GARC = "GARC"
    NDS = "NDS"
    RARC = "RARC"


Contents = Sarc | Bars | Darc | Garc | Rom | Rarc


class Files(Protocol):
    """Expose member contents and edits while retaining the container format's placement rules."""

    @property
    def kind(self) -> ContainerKind: ...

    def items(self) -> list[tuple[str, Buffer]]: ...

    def replace(self, name: str, data: bytes) -> None: ...

    def add(self, name: str, data: bytes) -> None: ...

    def remove(self, name: str) -> None: ...

    def write(self) -> bytes: ...


def files_of(contents: Contents) -> Files:
    match contents:
        case Sarc():
            return _SarcFiles(contents)
        case Bars():
            return _BarsFiles(contents)
        case Darc():
            return _DarcFiles(contents)
        case Garc():
            return _GarcFiles(contents)
        case Rom():
            return _NdsFiles(contents)
        case Rarc():
            return _RarcFiles(contents)


@dataclass(slots=True)
class _SarcFiles:
    contents: Sarc
    kind: ContainerKind = ContainerKind.SARC

    def items(self) -> list[tuple[str, Buffer]]:
        return [(_sarc_name(file), file.data) for file in self.contents.files]

    def replace(self, name: str, data: bytes) -> None:
        for file in self.contents.files:
            if _sarc_name(file) == name:
                file.data = data
                return

    def add(self, name: str, data: bytes) -> None:
        try:
            sarc.name_hash(name)
        except WriteError as error:
            raise EditError(f"cannot encode SARC member name {name!r}") from error

        alignment = max((file.alignment for file in self.contents.files), default=1)
        self.contents.files.append(sarc.SarcFile(name, data, alignment))

    def remove(self, name: str) -> None:
        files = self.contents.files
        index = next(i for i, file in enumerate(files) if _sarc_name(file) == name)
        del files[index]

    def write(self) -> bytes:
        return sarc.write(self.contents)


def _sarc_name(file: sarc.SarcFile) -> str:
    return file.name if file.name is not None else f"{file.name_hash:08X}"


@dataclass(slots=True)
class _BarsFiles:
    contents: Bars
    kind: ContainerKind = ContainerKind.BARS

    def items(self) -> list[tuple[str, Buffer]]:
        return [(entry.name, entry.file) for entry in self.contents.entries if entry.file is not None]

    def replace(self, name: str, data: bytes) -> None:

        old = next(file for found, file in self.items() if found == name)

        # Distinct replacements must not merge unrelated BARS entries that received the same bytes object.
        replacement = memoryview(data)
        # Existing aliases retain their shared file identity.
        for entry in self.contents.entries:
            if entry.file is old:
                entry.file = replacement

    def add(self, name: str, data: bytes) -> None:
        raise UnsupportedError(f"cannot add BARS entry {name!r}: AMTA editing is unsupported")

    def remove(self, name: str) -> None:
        raise UnsupportedError(f"cannot remove BARS entry {name!r}: AMTA editing is unsupported")

    def write(self) -> bytes:
        return bars.write(self.contents)


@dataclass(slots=True)
class _DarcFiles:
    contents: Darc
    kind: ContainerKind = ContainerKind.DARC

    def items(self) -> list[tuple[str, Buffer]]:
        return [
            (self.contents.path_of(index), entry.data)
            for index, entry in enumerate(self.contents.entries)
            if entry.data is not None
        ]

    def replace(self, name: str, data: bytes) -> None:
        for index, entry in enumerate(self.contents.entries):
            if entry.data is not None and self.contents.path_of(index) == name:
                entry.data = data
                return

    def add(self, name: str, data: bytes) -> None:
        if "\0" in name:
            raise EditError(f"darc path {name!r} contains a zero character")
        try:
            name.encode(darc.NAME_ENCODINGS[self.contents.byte_order])
        except UnicodeEncodeError as error:
            raise EditError(f"cannot encode darc path {name!r} as UTF-16") from error

        *folders, file = name.split(darc.SEPARATOR)
        parent = 0
        for folder in folders:
            parent = self._child(parent, folder)

        entry = darc.DarcEntry(file, parent, data)
        self._insert(_darc_folder_end(self.contents, parent), entry)

    def remove(self, name: str) -> None:
        contents = self.contents
        index = next(
            i for i, entry in enumerate(contents.entries) if entry.data is not None and contents.path_of(i) == name
        )

        del contents.entries[index]
        for entry in contents.entries:
            if entry.parent > index:
                entry.parent -= 1

        if contents.data_order is not None:
            order = [each for each in contents.data_order if each != index]
            contents.data_order = [each - 1 if each > index else each for each in order]

    def _child(self, parent: int, name: str) -> int:
        entries = self.contents.entries
        for index in range(parent + 1, _darc_folder_end(self.contents, parent)):
            entry = entries[index]
            if entry.parent == parent and entry.data is None and entry.name == name:
                return index

        index = _darc_folder_end(self.contents, parent)
        self._insert(index, darc.DarcEntry(name, parent))
        return index

    def _insert(self, index: int, new: darc.DarcEntry) -> None:
        contents = self.contents
        for entry in contents.entries:
            if entry.parent >= index:
                entry.parent += 1

        contents.entries.insert(index, new)
        if contents.data_order is not None:
            order = [each + 1 if each >= index else each for each in contents.data_order]
            contents.data_order = order + ([index] if new.data is not None else [])

    def write(self) -> bytes:
        return darc.write(self.contents)


def _darc_folder_end(contents: Darc, folder: int) -> int:
    end = folder + 1
    while end < len(contents.entries) and _darc_is_descendant(contents, end, folder):
        end += 1

    return end


def _darc_is_descendant(contents: Darc, index: int, folder: int) -> bool:
    while index != 0:
        index = contents.entries[index].parent
        if index == folder:
            return True

    return folder == 0


@dataclass(slots=True)
class _GarcFiles:
    contents: Garc
    kind: ContainerKind = ContainerKind.GARC

    def items(self) -> list[tuple[str, Buffer]]:
        found: list[tuple[str, Buffer]] = []
        for index, entry in enumerate(self.contents.entries):
            for number, data in sorted(entry.subfiles.items()):
                found.append((_garc_file_name(index, number, entry), data))

        return found

    def replace(self, name: str, data: bytes) -> None:
        index, number = _parse_garc_file_name(name)
        self.contents.entries[index].subfiles[number] = data

    def add(self, name: str, data: bytes) -> None:
        index, number = _parse_garc_file_name(name)
        entries = self.contents.entries
        if index == len(entries) and number == 0:
            entries.append(garc.GarcEntry({0: data}))
        elif index < len(entries):
            if number in entries[index].subfiles:
                raise EditError(f"cannot add GARC member {name!r}: entry {index} already has subfile {number}")

            entries[index].subfiles[number] = data
        else:
            raise EditError(f"cannot add GARC member {name!r}. New entries must start at {len(entries)}/0")

    def remove(self, name: str) -> None:
        index, number = _parse_garc_file_name(name)
        entries = self.contents.entries
        subfiles = entries[index].subfiles
        if len(subfiles) > 1:
            del subfiles[number]
        elif index == len(entries) - 1:
            entries.pop()
        else:
            raise EditError(f"cannot remove GARC entry {index}: later entry IDs would change")

    def write(self) -> bytes:
        return garc.write(self.contents)


def _parse_garc_file_name(name: str) -> tuple[int, int]:
    entry, separator, number = name.partition(SUBFILE_SEPARATOR)
    try:
        entry_index = int(entry)
        subfile_index = int(number) if separator else 0
    except ValueError as error:
        raise EditError(f"cannot parse GARC member name {name!r}. Use a decimal entry or entry/subfile pair") from error

    if entry_index < 0:
        raise EditError(f"entry index for GARC must be nonnegative, got {entry_index}")

    if not 0 <= subfile_index < garc.MAX_SUBFILES:
        last = garc.MAX_SUBFILES - 1
        raise EditError(f"subfile number for GARC must be between 0 and {last}, got {subfile_index}")

    if entry != str(entry_index) or (separator and number != str(subfile_index)):
        raise EditError(f"member name {name!r} must use plain decimal numbers for GARC")

    return entry_index, subfile_index


def _garc_file_name(index: int, number: int, entry: garc.GarcEntry) -> str:
    if list(entry.subfiles) == [0]:
        return str(index)

    return f"{index}{SUBFILE_SEPARATOR}{number}"


@dataclass(slots=True)
class _NdsFiles:
    contents: Rom
    kind: ContainerKind = ContainerKind.NDS

    def items(self) -> list[tuple[str, Buffer]]:
        files = self.contents.files
        return [(path, files[file_id]) for path, file_id in self.contents.paths.items()]

    def replace(self, name: str, data: bytes) -> None:
        nds.replace(self.contents, name, data)

    def add(self, name: str, data: bytes) -> None:
        raise UnsupportedError(f"cannot add ROM member {name!r}: changing the file table is unsupported")

    def remove(self, name: str) -> None:
        raise UnsupportedError(f"cannot remove ROM member {name!r}: changing the file table is unsupported")

    def write(self) -> bytes:
        return nds.write(self.contents)


@dataclass(slots=True)
class _RarcFiles:
    contents: Rarc
    kind: ContainerKind = ContainerKind.RARC
    _decompressed: dict[int, bytes] = field(default_factory=dict)

    def items(self) -> list[tuple[str, Buffer]]:
        return [(path, self._data(file)) for path, file in self.contents.walk()]

    def replace(self, name: str, data: bytes) -> None:
        file = self.contents.find(name)
        if file is None:
            raise NotFoundError(f"no RARC member named {name!r}")

        self._decompressed.pop(id(file), None)
        compression = file.compression
        if compression is None:
            file.data = data
        elif compression == "Yaz0":
            file.data = yaz0.compress(data)
        else:
            raise UnsupportedError(f"unsupported RARC compression {compression!r} for member {name!r}")

    def add(self, name: str, data: bytes) -> None:
        raise UnsupportedError(f"cannot add RARC member {name!r}: changing the directory tree is unsupported")

    def remove(self, name: str) -> None:
        raise UnsupportedError(f"cannot remove RARC member {name!r}: changing the directory tree is unsupported")

    def write(self) -> bytes:
        return rarc.write(self.contents)

    def _data(self, file: RarcFile) -> Buffer:
        if file.compression is None:
            return file.data

        found = self._decompressed.get(id(file))
        if found is None:
            found = file.contents()
            self._decompressed[id(file)] = found

        return found
