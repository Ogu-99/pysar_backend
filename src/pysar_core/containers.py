"""Open and edit files inside game containers.

open_container() reads a container and preserves its compression. Use Container.open() to parse a member.
Call keep() to include changes to an opened member when saving the container. Nested containers are supported.
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, Self

from pysar_core import opening
from pysar_core.binary import Buffer, view_of
from pysar_core.container_files import ContainerKind, Contents, files_of
from pysar_core.errors import EditError, FormatError, NotFoundError
from pysar_core.filesystem import ContainedPath, FileSource, StrPath, read_file, save_file
from pysar_core.formats import Detected, FileKind, bars, darc, garc, lz, nds, rarc, sarc, yaz0, zstd
from pysar_core.formats.detection import detect
from pysar_core.model import SoundArchive
from pysar_core.model.loose_files import LooseFile

SIGNATURE_SIZE = 4


@dataclass(frozen=True, slots=True)
class ContainedFile:
    name: str
    kind: FileKind | ContainerKind | None
    magic: str | None
    size: int


class Kept(Protocol):
    """A retained member that can serialize its current contents."""

    def to_bytes(self) -> bytes: ...


_READERS: dict[ContainerKind, Callable[[Buffer], Contents]] = {
    ContainerKind.SARC: sarc.read,
    ContainerKind.BARS: bars.read,
    ContainerKind.DARC: darc.read,
    ContainerKind.GARC: garc.read,
    ContainerKind.NDS: nds.read,
    ContainerKind.RARC: rarc.read,
}


@dataclass(frozen=True, slots=True)
class _Compression:
    is_compressed: Callable[[Buffer], bool]
    decompress: Callable[[Buffer], bytes]
    compress: Callable[[bytes], bytes]


_COMPRESSIONS: tuple[_Compression, ...] = (
    _Compression(lz.is_lz, lz.decompress, lz.compress),
    _Compression(yaz0.is_yaz0, yaz0.decompress, yaz0.compress),
    _Compression(zstd.is_zstd, zstd.decompress, zstd.compress),
)


class Container:
    """A container with optional retained member models.

    Serialization writes changes from retained members and recompresses only changed content.
    """

    def __init__(
        self,
        contents: Contents,
        path: Path | None = None,
        *,
        compressed: bytes | None = None,
        compress: Callable[[bytes], bytes] = lz.compress,
    ) -> None:
        self.contents = contents
        self.path = path

        self.compressed = compressed
        self._compress = compress
        self._files = files_of(contents)
        self._needs_compression = False
        self._file_data: dict[str, Buffer] | None = None
        self._kept: dict[str, Kept] = {}
        self._serialized_edit_states: dict[str, object] = {}

    @classmethod
    def read(cls, source: FileSource) -> Self:
        data, path = read_file(source)
        kind = _container_kind(data)
        if kind is not None:
            return cls(_READERS[kind](data), path)

        for compression in _COMPRESSIONS:
            if compression.is_compressed(data):
                inner = compression.decompress(data)
                kind = _container_kind(inner)
                if kind is None:
                    raise FormatError(
                        f"decompressed signature {bytes(inner[:SIGNATURE_SIZE])!r} is not a container", code="bad-magic"
                    )

                contents = _READERS[kind](inner)
                return cls(contents, path, compressed=data, compress=compression.compress)

        raise FormatError(f"unrecognized container signature {bytes(data[:SIGNATURE_SIZE])!r}", code="bad-magic")

    @classmethod
    def read_if_container(cls, data: bytes) -> Self | None:
        """Open recognized containers or return None for other data.

        Malformed recognized formats raise FormatError. Invalid LZ data returns None because its signature is ambiguous.
        """
        if is_container(data):
            return cls.read(data)

        for compression in _COMPRESSIONS:
            if not compression.is_compressed(data):
                continue
            try:
                inner = compression.decompress(data)
            except FormatError:
                # LZ has only a one-byte signature. Unrelated binary files can match it.
                if compression.is_compressed is lz.is_lz:
                    return None
                raise

            kind = _container_kind(inner)
            if kind is None:
                return None
            return cls(_READERS[kind](inner), compressed=data, compress=compression.compress)

        return None

    @property
    def kind(self) -> ContainerKind:
        return self._files.kind

    @property
    def files(self) -> list[ContainedFile]:
        return [_contained(name, data) for name, data in self._files.items()]

    @property
    def sound_archives(self) -> list[str]:
        files = self.files
        return [file.name for file in files if file.kind is FileKind.SOUND_ARCHIVE]

    def data(self, name: str) -> bytes:
        return bytes(self._data_view(name))

    def extract(self, name: str, to: StrPath) -> Path:
        target = Path(to)
        save_file(target, self._data_view(name))
        return target

    def open(self, name: str) -> SoundArchive | LooseFile | Self:
        """Open a member without retaining it for later serialization.

        Use keep() to save its edits with this container.
        """
        data = self.data(name)
        container = self.read_if_container(data)
        if container is not None:
            return container

        opened = opening.open(data)
        if isinstance(opened, SoundArchive):
            stored_name = self._shared_names(name)[0]
            self._serialized_edit_states[stored_name] = opened.history.state
            if self.path is not None:
                opened.opened_from = ContainedPath(self.path, name)

        return opened

    def keep(self, name: str, opened: Kept) -> None:
        """Retain a member object for serialization with the container.

        BARS aliases share one retained object. Retaining a nested container must not create a cycle.
        """
        self._data_view(name)
        if isinstance(opened, Container):
            self._check_kept_container(opened)

        names = self._shared_names(name)
        stored_name = names[0]
        previous = self._kept.get(stored_name)
        if len(names) > 1 and previous is not None and previous is not opened:
            archive = _kept_archive(previous)
            if archive is None or archive is not _kept_archive(opened):
                raise EditError(f"shared BARS member {name!r} already has a retained object")

        # Retaining an object does not prove it matches the stored bytes. open() records that state.
        self._kept[stored_name] = opened

    def kept(self, name: str) -> Kept | None:
        return self._kept.get(self._shared_names(name)[0])

    def replace(self, name: str, data: Buffer) -> None:
        """Replace a member and forget its retained object.

        Known sound files must keep their format family and platform.
        """
        new = bytes(data)
        _check_same_kind(self._data_view(name), new, name)
        self._replace_file_data(name, new)
        self._forget_kept(name)

    def add(self, name: str, data: Buffer) -> None:
        if name in self._data_by_name():
            raise EditError(f"{self.kind.value.lower()} already contains {name!r}")

        self._files.add(name, bytes(data))
        self._needs_compression = True
        self._file_data = None
        self._rename_kept_garc_files()

    def remove(self, name: str) -> None:
        self._data_view(name)
        self._files.remove(name)
        self._forget_kept(name)
        self._needs_compression = True
        self._file_data = None
        self._rename_kept_garc_files()

    def to_bytes(self) -> bytes:
        self._write_kept_files()
        if self.compressed is None:
            return self._files.write()

        if self._needs_compression:
            self.compressed = self._compress(self._files.write())
            self._needs_compression = False

        return self.compressed

    def save(self, path: StrPath | None = None) -> None:
        """Write retained edits and mark contained archives as saved.

        Args:
            path: Destination path. None uses the path this container was read from.
        """
        target = Path(path) if path is not None else self.path
        if target is None:
            raise EditError("container has no destination path. Pass a path to save()")

        archives = list(self._kept_archives(target))
        if any(model.history.editing for model, _ in archives):
            raise EditError("cannot save during an archive edit. Finish the edit first")

        save_file(target, self.to_bytes())
        self.path = target
        for model, source in archives:
            model.opened_from = source
            model.history.mark_saved()

    def _check_kept_container(self, opened: "Container") -> None:
        pending = [opened]
        visited: set[int] = set()
        while pending:
            container = pending.pop()
            if container is self:
                raise EditError("retaining this container would create a containment cycle")

            if id(container) in visited:
                continue

            visited.add(id(container))
            pending.extend(child for child in container._kept.values() if isinstance(child, Container))

    def _kept_archives(self, path: Path) -> Iterator[tuple[SoundArchive, ContainedPath | None]]:
        pending: list[tuple[Container, Path | None]] = [(self, path)]
        while pending:
            container, source_path = pending.pop()
            for name, kept in container._kept.items():
                if isinstance(kept, Container):
                    pending.append((kept, None))
                    continue
                model = _kept_archive(kept)
                if model is None:
                    continue
                source = ContainedPath(source_path, name) if source_path is not None else None
                yield model, source

    def _write_kept_files(self) -> None:
        for name, kept in self._kept.items():
            edits = _edits_of(kept)
            if edits is not None and self._serialized_edit_states.get(name) is edits:
                continue

            data = kept.to_bytes()
            previous = self._data_view(name)
            if data != previous:
                _check_same_kind(previous, data, name)
                self._replace_file_data(name, data)

            if edits is not None:
                self._serialized_edit_states[name] = edits
            else:
                self._serialized_edit_states.pop(name, None)

    def _data_by_name(self) -> dict[str, Buffer]:
        if self._file_data is None:
            by_name: dict[str, Buffer] = {}
            for name, data in self._files.items():
                by_name.setdefault(name, data)

            self._file_data = by_name

        return self._file_data

    def _data_view(self, name: str) -> Buffer:
        data = self._data_by_name().get(name)
        if data is None:
            raise NotFoundError(f"{self.kind.value.lower()} has no file {name!r}")

        return data

    def _replace_file_data(self, name: str, data: bytes) -> None:
        stored_name = self._shared_names(name)[0]
        self._files.replace(name, data)
        self._serialized_edit_states.pop(stored_name, None)
        self._needs_compression = True
        self._file_data = None

    def _forget_kept(self, name: str) -> None:
        stored_name = self._shared_names(name)[0]
        self._kept.pop(stored_name, None)
        self._serialized_edit_states.pop(stored_name, None)

    def _shared_names(self, name: str) -> tuple[str, ...]:
        if self.kind is not ContainerKind.BARS:
            return (name,)

        files = self._data_by_name()
        data = files.get(name)
        if data is None:
            return (name,)

        return tuple(found for found, other in files.items() if other is data)

    def _rename_kept_garc_files(self) -> None:
        if self.kind is not ContainerKind.GARC:
            return

        for name in self._kept.keys() | self._serialized_edit_states.keys():
            entry, separator, number = name.partition("/")
            if separator and number != "0":
                continue
            renamed = entry if separator else f"{entry}/0"
            if renamed not in self._data_by_name():
                continue
            if name in self._kept:
                self._kept[renamed] = self._kept.pop(name)
            if name in self._serialized_edit_states:
                self._serialized_edit_states[renamed] = self._serialized_edit_states.pop(name)

    def __repr__(self) -> str:
        where = self.path.name if self.path is not None else "in memory"
        return f"<{self.kind.value} {where}, {len(self._files.items())} files>"


def _kept_archive(kept: Kept) -> SoundArchive | None:
    if isinstance(kept, SoundArchive):
        return kept

    if isinstance(kept, opening.ArchiveWrapper):
        return kept.model

    return None


def _edits_of(kept: Kept) -> object | None:
    model = _kept_archive(kept)
    if model is None or model.history.editing:
        return None
    return model.history.state


def open_container(source: FileSource) -> Container:
    return Container.read(source)


def save_into_container(archive: SoundArchive | opening.ArchiveWrapper, path: StrPath | None = None) -> None:
    """Replace an archive in its original container and mark its edits as saved.

    Args:
        path: Destination for the updated container. None overwrites the original container.
    """
    model = opening.model_of(archive)
    inside = model.opened_from
    if inside is None:
        raise EditError("archive has no source container. Save it to a file instead")
    if model.history.editing:
        raise EditError("cannot save during an archive edit. Finish the edit first")

    target = inside.container if path is None else Path(path)
    container = Container.read(inside.container)
    container.replace(inside.name, model.to_bytes())
    container.save(target)
    model.opened_from = ContainedPath(target, inside.name)
    model.history.mark_saved()


def is_container(data: Buffer) -> bool:
    data = view_of(data)
    data = data.cast("B") if data.c_contiguous else memoryview(data.tobytes())
    return _container_kind(data) is not None


def kind_of(data: Buffer) -> FileKind | ContainerKind | None:
    detected = _detect_file(data)
    return detected.kind if isinstance(detected, Detected) else detected


def _detect_file(data: Buffer) -> Detected | ContainerKind | None:
    data = view_of(data)
    data = data.cast("B") if data.c_contiguous else memoryview(data.tobytes())
    container = _container_kind(data)
    if container is not None:
        return container

    try:
        return detect(data)
    except FormatError:
        return None


def _container_kind(data: Buffer) -> ContainerKind | None:
    if sarc.is_sarc(data):
        return ContainerKind.SARC

    if bars.is_bars(data):
        return ContainerKind.BARS

    if darc.is_darc(data):
        return ContainerKind.DARC

    if garc.is_garc(data):
        return ContainerKind.GARC

    if nds.is_nds(data):
        return ContainerKind.NDS

    if rarc.is_rarc(data):
        return ContainerKind.RARC

    return None


def _contained(name: str, data: Buffer) -> ContainedFile:
    detected = _detect_file(data)
    if isinstance(detected, Detected):
        return ContainedFile(name, detected.kind, detected.magic, len(data))

    kind = detected
    magic = None
    if kind is not None and kind is not ContainerKind.NDS:
        magic = bytes(data[:SIGNATURE_SIZE]).decode("ascii")
    return ContainedFile(name, kind, magic, len(data))


def _kind_description(detected: Detected | ContainerKind | None) -> str:
    if isinstance(detected, Detected):
        return f"{detected.platform.value} {detected.magic}"
    return "unrecognized data" if detected is None else detected.value


def _check_same_kind(old: Buffer, new: Buffer, name: str) -> None:
    expected = _detect_file(old)
    if expected is None:
        return

    actual = _detect_file(new)
    if isinstance(expected, ContainerKind):
        if actual is not expected:
            raise EditError(f"replacement for {name!r} must be {expected.value}, got {_kind_description(actual)!r}")

        return

    if (
        not isinstance(actual, Detected)
        or actual.kind is not expected.kind
        or actual.family is not expected.family
        or actual.platform is not expected.platform
    ):
        raise EditError(
            f"replacement for {name!r} must be a {expected.platform.value} {expected.magic} file. "
            f"Got {_kind_description(actual)!r}"
        )


__all__ = [
    "ContainedFile",
    "Container",
    "ContainerKind",
    "Kept",
    "is_container",
    "kind_of",
    "open_container",
    "save_into_container",
]
