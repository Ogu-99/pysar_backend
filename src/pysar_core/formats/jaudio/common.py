from typing import TYPE_CHECKING, Any

from pysar_core.binary import BinaryReader
from pysar_core.binary.kinds import Kind
from pysar_core.binary.structs import Padding
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.versions import Version, VersionRange

if TYPE_CHECKING:
    from pysar_core.binary.contexts import ReadContext, WriteContext

ALIGNMENT = 0x20
TAG_SIZE = 4
OFFSET_SIZE = 4
NAME_ENCODING = "ascii"

VERSION = Version(1, 0)
VERSIONS = VersionRange(VERSION, VERSION)


def encode_name(name: str) -> bytes:
    try:
        encoded = name.encode(NAME_ENCODING)
    except UnicodeEncodeError:
        raise WriteError(f"The name {name!r} is not ASCII.") from None

    if b"\0" in encoded:
        raise WriteError(f"The name {name!r} contains a null character.")

    return encoded


class Tag(Padding):
    def __init__(self, tag: bytes) -> None:
        super().__init__(len(tag))
        self.tag = tag

    @property
    def format(self) -> str:
        return f"{self.size}s"

    @property
    def value_count(self) -> int:
        return 1

    def decode(self, context: "ReadContext", values: tuple[Any, ...], offset: int) -> Any:
        (found,) = values
        if found != self.tag:
            raise FormatError( f"Expected a {self.tag.decode()} record, got {found!r}", offset=offset)

        return None

    def encode(
        self, context: "WriteContext", value: Any, offset: int
    ) -> tuple[Any, ...]:
        return (self.tag,)


class FixedName(Kind):
    def __init__(self, size: int) -> None:
        self.size = size

    @property
    def format(self) -> str:
        return f"{self.size}s"

    def decode(self, context: "ReadContext", values: tuple[Any, ...], offset: int) -> Any:
        (raw,) = values
        name, _, rest = raw.partition(b"\0")
        if any(rest):
            raise UnsupportedError("Names with bytes after their end aren't supported", offset=offset)

        try:
            return name.decode(NAME_ENCODING)
        except UnicodeDecodeError:
            raise FormatError("A name isn't ASCII", offset=offset) from None

    def encode(self, context: "WriteContext", value: Any, offset: int) -> tuple[Any, ...]:
        try:
            raw = value.encode(NAME_ENCODING)
        except UnicodeEncodeError:
            raise WriteError(f"The name {value!r} isn't ASCII") from None

        if len(raw) > self.size or b"\0" in raw:
            raise WriteError(f"Names of up to {self.size} letters fit, not {value!r}")

        return (raw.ljust(self.size, b"\0"),)


def check_tag(reader: BinaryReader, offset: int, tag: bytes) -> None:
    found = reader.bytes_at(offset, len(tag))
    if found != tag:
        raise FormatError(f"Expected a {tag.decode()} record, got {found!r}", offset=offset)


def check_zeros(reader: BinaryReader, start: int, end: int, what: str) -> None:
    if end < start:
        raise UnsupportedError(f"{what} files with overlapping parts aren't supported")

    if reader.view_at(start, end - start) != bytes(end - start):
        raise UnsupportedError(f"{what} files with data between their parts aren't supported", offset=start)
