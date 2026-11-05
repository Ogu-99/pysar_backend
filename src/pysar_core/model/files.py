"""Keep archive file data and its lazily parsed contents.

SoundFile and WaveArchive keep raw data alongside lazily parsed contents.
Parsed contents are mutable and serialized when saved. Use peek_contents()
for reads that should leave raw files untouched, and Serialized or Peeked to
share work within an operation. External-file paths and sizes are metadata
here. Loading and saving those files belongs to the archive adapters.
"""

from typing import Any

from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.formats import Detected, FileKind
from pysar_core.formats.detection import detect
from pysar_core.formats.support import FileFormat, format_of
from pysar_core.model.history import History

MAGIC_SIZE = 4

_RAW_CONTENTS = ("Raw wave data cannot be parsed without the file that describes its waves.")


class _FileData:
    # History swaps one state object, preserving parsed edits across undo/redo.
    # Caches hold weak references to the same object as a generation token.
    __slots__ = ("__weakref__", "contents", "file_format", "raw")

    def __init__(self, raw: bytes | memoryview) -> None:
        self.raw: bytes | memoryview = raw
        if isinstance(raw, memoryview):
            self.raw = raw.cast("B") if raw.c_contiguous else raw.tobytes()

        self.contents: Any = None
        self.file_format: FileFormat | None = None

    def detect(self) -> Detected | None:
        try:
            return detect(self.raw)
        except FormatError:
            return None

    def find_format(self, declared: Detected | None) -> FileFormat:
        detected = declared or self.detect()
        if detected is None:
            magic = bytes(self.raw[:MAGIC_SIZE])
            raise UnsupportedError(
                f"Cannot parse the unknown file signature {magic!r}."
            )

        return format_of(detected.family, detected.platform, detected.kind)


class StoredFile:
    __slots__ = ("_data", "declared", "external_path", "external_size")

    def __init__(
        self,
        data: bytes | memoryview = b"",
        *,
        external_path: str | None = None,
        external_size: int = 0,
        declared: Detected | None = None,
    ) -> None:
        self._data = _FileData(data)
        # External paths are relative to the archive.
        self.external_path = external_path
        # The size of an external file as the archive records it. The game
        # reads no more than this.
        self.external_size = external_size
        # What the file is as the archive says, for a kind of file without a
        # header, like JAudio2's sequences. None for files that tell it.
        self.declared = declared

    @property
    def is_external(self) -> bool:
        """Whether the file sits next to the archive, which stores its path."""
        return self.external_path is not None

    def hold_data(self, data: bytes | memoryview) -> None:
        if not self.is_empty:
            raise ValueError("Cannot hold data for a file that already has data.")

        self._data = _FileData(data)

    @property
    def is_loaded(self) -> bool:
        return self._data.file_format is not None

    @property
    def is_empty(self) -> bool:
        """Whether the file has no data. Unlike size, this never serializes."""
        return self._data.file_format is None and not len(self._data.raw)

    @property
    def data(self) -> bytes:
        """The file as it would be saved, with parsed contents serialized."""
        state = self._data
        if state.file_format is not None:
            return state.file_format.write(state.contents)

        return bytes(state.raw)

    @property
    def size(self) -> int:
        """The size of the file. Cheap unless the contents have been parsed."""
        if self._data.file_format is not None:
            return len(self.data)

        return len(self._data.raw)

    @property
    def magic(self) -> str | None:
        """The format's signature, like "RBNK", or None for unknown data."""
        detected = self.detected
        return None if detected is None else detected.magic

    @property
    def kind(self) -> FileKind | None:
        """The kind of file, None for unknown data."""
        detected = self.detected
        return None if detected is None else detected.kind

    @property
    def detected(self) -> Detected | None:
        """What the file's header says about it, None for unknown data.

        A file whose kind the archive declares is of that kind, see declared.
        """
        if self.declared is not None:
            return self.declared

        return self._data.detect()

    def has_data(self, data: bytes | memoryview) -> bool:
        """Return whether the file holds exactly this data.

        This is cheap when it's handed the same object the file was created
        with, or data of another size. Otherwise it copies both.
        """
        state = self._data
        if state.file_format is not None:
            return self.data == bytes(data)

        if state.raw is data:
            return True

        size = data.nbytes if isinstance(data, memoryview) else len(data)
        if len(state.raw) != size:
            return False

        # Python compares memoryviews element by element, but bytes with a
        # fast memcmp.
        return bytes(state.raw) == bytes(data)

    def peek_contents(self) -> Any:
        """Return existing parsed contents or parse without retaining them.

        A temporary parse can be changed without affecting the file. An
        existing parse is shared with contents and must not be changed by
        readers.
        """
        state = self._data
        if state.file_format is not None:
            return state.contents

        return state.find_format(self.declared).read(state.raw)

    @property
    def contents(self) -> Any:
        """The parsed file, like an rbnk.Rbnk, parsed on first access."""
        state = self._data
        if state.file_format is None:
            file_format = state.find_format(self.declared)
            state.contents = file_format.read(state.raw)
            state.file_format = file_format

        return state.contents

    def replace_data(self, data: bytes | memoryview, history: History) -> None:
        """Give the file new data, as one undoable step.

        Parsed contents are dropped along with the old data.
        """
        history.set(self, "_data", _FileData(data))

    def snapshot(self) -> object:
        """Return a weak-referenceable token for this generation of raw data.

        Parsing and editing contents do not change the token. Replacing raw
        data does, and undo restores the earlier token. matches_snapshot()
        compares current serialized contents with the token's original bytes.
        """
        return self._data

    def matches_snapshot(self, snapshot: object, serialized: "Serialized") -> bool:
        """Return whether the file still holds the data of a snapshot."""
        if not isinstance(snapshot, _FileData):
            raise TypeError("The snapshot must come from StoredFile.snapshot().")

        if self._data is snapshot and snapshot.file_format is None:
            return True

        return serialized.data(self) == bytes(snapshot.raw)


class Serialized:
    """The serialized data of parsed files, made at most once per file.

    Saving and validating look at the data and size of the same files many
    times, and parsed files would be serialized again every time. Create one of
    these per operation, during which nothing may change.
    """

    def __init__(self) -> None:
        self._data: dict[int, tuple[StoredFile, bytes]] = {}

    def data(self, stored: StoredFile) -> bytes | memoryview:
        """Return the file's data, or a view of the data it was loaded with."""
        if not stored.is_loaded:
            return stored._data.raw

        # The entry keeps the file alive, so its id can't be reused meanwhile
        cached = self._data.get(id(stored))
        if cached is None:
            cached = (stored, stored.data)
            self._data[id(stored)] = cached

        return cached[1]

    def size(self, stored: StoredFile) -> int:
        return len(self.data(stored))


class Peeked:
    """The contents of files, each parsed only once by peek_contents().

    Operations that only look at many files, like finding what's unused, read
    some of them more than once. Create one of these per operation, during
    which nothing may change.
    """

    def __init__(self) -> None:
        self._contents: dict[int, tuple[StoredFile, Any]] = {}

    def contents(self, stored: StoredFile) -> Any:
        # The entry keeps the file alive, so its id can't be reused meanwhile
        cached = self._contents.get(id(stored))
        if cached is None:
            cached = (stored, stored.peek_contents())
            self._contents[id(stored)] = cached

        return cached[1]


class WaveArchive(StoredFile):
    """The waves played by banks and wave sounds.

    On the Wii, a wave archive belongs to the files that use it and is stored
    next to them. On the newer platforms it's an item of its own, with a name
    and its own file.
    """

    __slots__ = ("load_individually", "name")

    def __init__(
        self,
        data: bytes | memoryview = b"",
        *,
        name: str | None = None,
        external_path: str | None = None,
        load_individually: bool = False,
        declared: Detected | None = None,
    ) -> None:
        super().__init__(data, external_path=external_path, declared=declared)
        self.name = name
        # Whether the game can load single waves of the archive, instead of
        # all of them. Only the newer platforms can.
        self.load_individually = load_individually

    def __repr__(self) -> str:
        return f"<WaveArchive {self.name or 'unnamed'}, {self.size} bytes>"


class RawWaveData(WaveArchive):
    __slots__ = ()

    def __repr__(self) -> str:
        return f"<RawWaveData, {self.size} bytes>"

    @property
    def detected(self) -> None:
        return None

    @property
    def samples(self) -> bytes | memoryview:
        """The samples as they are stored, without copying them."""
        return self._data.raw

    def peek_contents(self) -> Any:
        raise UnsupportedError(_RAW_CONTENTS)

    @property
    def contents(self) -> Any:
        raise UnsupportedError(_RAW_CONTENTS)


class SoundFile(StoredFile):
    """A bank, sequence, wave sound data or stream file."""

    __slots__ = ("wave_archive",)

    def __init__(
        self,
        data: bytes | memoryview = b"",
        *,
        external_path: str | None = None,
        external_size: int = 0,
        wave_archive: WaveArchive | None = None,
        declared: Detected | None = None,
    ) -> None:
        super().__init__(
            data,
            external_path=external_path,
            external_size=external_size,
            declared=declared,
        )
        # On the Wii, the waves of a bank or wave sound file, which every group
        # stores next to it.
        self.wave_archive = wave_archive

    def __repr__(self) -> str:
        where = self.external_path or f"{self.size} bytes"
        magic = self.magic or ("empty" if self.is_empty else "unknown")
        return f"<SoundFile {magic}, {where}>"
