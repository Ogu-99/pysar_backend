"""Store archive file bytes and parse their contents on demand.

SoundFile and WaveArchive parse their contents on demand. Parsed contents are mutable and serialized when saved.
Use peek_contents() to read a file without retaining a parse. Serialized and Peeked cache work during one operation.
Archive adapters load and save external files. The objects here only hold their paths and sizes.
"""

from typing import Any

from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.formats import Detected, FileKind
from pysar_core.formats.detection import detect
from pysar_core.formats.support import FileFormat, format_of
from pysar_core.model.history import History

MAGIC_SIZE = 4

_RAW_CONTENTS = "raw wave data needs its wave system metadata to be parsed"


class _FileData:
    # Undo restores this object with its parsed edits. Caches use it as a weak-referenceable token.
    __slots__ = ("__weakref__", "contents", "file_format", "raw")

    def __init__(self, raw: bytes | memoryview) -> None:
        self.raw: bytes | memoryview = raw
        if isinstance(raw, memoryview):
            self.raw = raw.cast("B") if raw.c_contiguous else raw.tobytes()

        self.contents: Any = None
        self.file_format: FileFormat | None = None

    @property
    def kept_bytes(self) -> int:
        """Bytes this data holds on its own. A view borrowed from the archive's buffer holds none."""
        return len(self.raw) if isinstance(self.raw, bytes) else 0

    def detect(self) -> Detected | None:
        try:
            return detect(self.raw)
        except FormatError:
            return None

    def find_format(self, declared: Detected | None) -> FileFormat:
        detected = declared or self.detect()
        if detected is None:
            magic = bytes(self.raw[:MAGIC_SIZE])
            raise UnsupportedError(f"cannot parse file signature {magic!r}")

        return format_of(detected.family, detected.platform, detected.kind)


class StoredFile:
    """Hold file data with optional external storage and format metadata.

    Args:
        external_path: Path relative to the archive. None means the file is stored inside it.
        external_size: Byte count recorded in the archive. Games may stop reading at this size.
        declared: Format supplied by the archive for headerless files. None uses header detection.
    """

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
        self.external_path = external_path
        self.external_size = external_size
        self.declared = declared

    @property
    def is_external(self) -> bool:
        return self.external_path is not None

    @property
    def kept_bytes(self) -> int:
        """Bytes of file data held on its own, which undo history counts for a removed file."""
        return self._data.kept_bytes

    def hold_data(self, data: bytes | memoryview) -> None:
        if not self.is_empty:
            raise ValueError("cannot load data into a nonempty file")

        self._data = _FileData(data)

    @property
    def is_loaded(self) -> bool:
        return self._data.file_format is not None

    @property
    def is_empty(self) -> bool:
        """Check for empty raw data without serializing parsed contents."""
        return self._data.file_format is None and not len(self._data.raw)

    @property
    def data(self) -> bytes:
        """Return saved bytes. Serialize parsed contents on each access."""
        state = self._data
        if state.file_format is not None:
            return state.file_format.write(state.contents)

        return bytes(state.raw)

    @property
    def raw(self) -> bytes | memoryview:
        """Return the bytes as read or last replaced without copying. Edits to parsed contents aren't in them."""
        return self._data.raw

    @property
    def size(self) -> int:
        """Return the byte count. Serialize the file if its contents have been parsed."""
        if self._data.file_format is not None:
            return len(self.data)

        return len(self._data.raw)

    @property
    def magic(self) -> str | None:
        """Return the format signature or None if the format is unknown."""
        detected = self.detected
        return None if detected is None else detected.magic

    @property
    def kind(self) -> FileKind | None:
        """Return None if the file format is unknown."""
        detected = self.detected
        return None if detected is None else detected.kind

    @property
    def detected(self) -> Detected | None:
        """Return the declared format or detect it from the header.

        Return None if detection fails.
        """
        if self.declared is not None:
            return self.declared

        return self._data.detect()

    def has_data(self, data: bytes | memoryview) -> bool:
        """Compare saved bytes with data. Parsed contents are serialized first."""
        state = self._data
        if state.file_format is not None:
            return self.data == bytes(data)

        if state.raw is data:
            return True

        size = data.nbytes if isinstance(data, memoryview) else len(data)
        if len(state.raw) != size:
            return False

        # bytes uses memcmp. Comparing memoryviews checks each element separately.
        return bytes(state.raw) == bytes(data)

    def peek_contents(self) -> Any:
        """Read parsed contents without retaining a new parse.

        Existing parsed contents are shared with contents. Callers must treat the result as read-only.
        """
        state = self._data
        if state.file_format is not None:
            return state.contents

        return state.find_format(self.declared).read(state.raw)

    @property
    def contents(self) -> Any:
        """Parse on first access and return the same mutable object on later reads."""
        state = self._data
        if state.file_format is None:
            file_format = state.find_format(self.declared)
            state.contents = file_format.read(state.raw)
            state.file_format = file_format

        return state.contents

    def replace_data(self, data: bytes | memoryview, history: History) -> None:
        """Replace raw bytes and discard parsed contents as one undoable step."""
        history.set(self, "_data", _FileData(data))

    def snapshot(self) -> object:
        """Return a weak-referenceable token for the current raw bytes.

        Parsing and editing contents keep the token. Replacing raw data changes it. Undo restores the earlier token.
        Use matches_snapshot() to compare saved contents with the token's original bytes.
        """
        return self._data

    def matches_snapshot(self, snapshot: object, serialized: "Serialized") -> bool:
        """Compare saved bytes with a token returned by snapshot()."""
        if not isinstance(snapshot, _FileData):
            raise TypeError(f"expected a StoredFile.snapshot() token, got {type(snapshot).__name__}")

        if self._data is snapshot and snapshot.file_format is None:
            return True

        return serialized.data(self) == bytes(snapshot.raw)


class Serialized:
    """Cache saved bytes during one operation.

    Files must remain unchanged while this cache is in use.
    """

    def __init__(self) -> None:
        self._data: dict[int, tuple[StoredFile, bytes]] = {}

    def data(self, stored: StoredFile) -> bytes | memoryview:
        """Return saved bytes without copying raw data when no parse exists."""
        if not stored.is_loaded:
            return stored._data.raw

        # Retain the file to prevent reuse of its identity while cached.
        cached = self._data.get(id(stored))
        if cached is None:
            cached = (stored, stored.data)
            self._data[id(stored)] = cached

        return cached[1]

    def size(self, stored: StoredFile) -> int:
        return len(self.data(stored))


class Peeked:
    """Cache read-only file contents during one operation.

    Files must remain unchanged while this cache is in use.
    """

    def __init__(self) -> None:
        self._contents: dict[int, tuple[StoredFile, Any]] = {}

    def contents(self, stored: StoredFile) -> Any:
        # Retain the file to prevent reuse of its identity while cached.
        cached = self._contents.get(id(stored))
        if cached is None:
            cached = (stored, stored.peek_contents())
            self._contents[id(stored)] = cached

        return cached[1]


class WaveArchive(StoredFile):
    """Store samples used by banks and wave sounds.

    Wii archives store these beside each referring file. Newer formats give them their own named archive entries.

    Args:
        load_individually: Allow the game to load separate waves. Supported only by newer Nintendo formats.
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
        """Return the original sample bytes without copying."""
        return self._data.raw

    def peek_contents(self) -> Any:
        raise UnsupportedError(_RAW_CONTENTS)

    @property
    def contents(self) -> Any:
        raise UnsupportedError(_RAW_CONTENTS)


class SoundFile(StoredFile):
    """Store a playable file and its optional Wii wave companion.

    Args:
        wave_archive: Sample data stored beside this file in every Wii archive group that contains it.
    """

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
        super().__init__(data, external_path=external_path, external_size=external_size, declared=declared)
        self.wave_archive = wave_archive

    def __repr__(self) -> str:
        where = self.external_path or f"{self.size} bytes"
        magic = self.magic or ("empty" if self.is_empty else "unknown")
        return f"<SoundFile {magic}, {where}>"
