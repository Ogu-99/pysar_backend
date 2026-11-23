"""Classify failures from parsing and editing sound resources.

PysarCoreError is the common base for errors applications can report to users. FormatError and UnsupportedError
carry a stable code like "truncated", the byte offset and the part being read, so applications can explain them without
matching message text. error_code() reads the code of any exception. MmlError stores source-line diagnostics and
InUseError identifies the objects preventing removal. RenderError names a missing companion file in stored_path.

Codes of FormatError and UnsupportedError:
    truncated: The data ends before something it declares.
    bad-offset: An offset or size points outside the data, or offsets loop.
    bad-count: A count is negative, too large or disagrees with another.
    bad-magic: A signature or byte order mark is wrong.
    bad-string: A string has no terminator or the wrong encoding.
    bad-value: A field holds a value its format doesn't allow.
    bad-reference: An item refers to another item that doesn't exist.
    missing-section: A block or section the format needs is absent.
    bad-layout: Blocks or files overlap or are placed where the format doesn't put them.
    unknown-version: The version field names a version no known layout reads.
    unsupported-feature: The data uses something this library can't read or preserve.
    malformed: Any other FormatError.
"""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager


class PysarCoreError(Exception):
    """Base for reportable library failures. Binary readers attach the nested field path in struct_path."""

    struct_path: tuple[str | int, ...] = ()


class _LocatedError(PysarCoreError):
    """An error in input data.

    Attributes:
        code: A stable kebab-case slug for the kind of problem, listed in the module docstring.
        offset: The byte offset of the problem, or None.
        where: A short noun for the part being read, like "the INFO block" or "bank 12". None when unknown.
    """

    code = "malformed"

    def __init__(
        self, message: str, *, offset: int | None = None, code: str | None = None, where: str | None = None
    ) -> None:
        self.offset = offset
        self.where = where
        if code is not None:
            self.code = code

        if offset is not None:
            message = f"{message} (at 0x{offset:X})"

        super().__init__(message)


class FormatError(_LocatedError):
    """The input violates its declared binary format."""


class UnsupportedError(_LocatedError):
    """The input uses a format feature this library cannot preserve."""

    code = "unsupported-feature"


def error_code(error: BaseException) -> str:
    """Return the code of a FormatError or UnsupportedError, or "unknown" for other exceptions."""
    return error.code if isinstance(error, _LocatedError) else "unknown"


@contextmanager
def reading(where: str) -> Iterator[None]:
    """Name the part being read in FormatErrors and UnsupportedErrors raised inside, unless they name one already."""
    try:
        yield
    except _LocatedError as error:
        if error.where is None:
            error.where = where

        raise


class WriteError(PysarCoreError):
    """The supplied data cannot be represented in the output format."""


class MmlError(PysarCoreError):
    """MML source contains mistakes. mistakes holds one-based line numbers paired with diagnostic messages."""

    def __init__(self, mistakes: list[tuple[int, str]]) -> None:
        self.mistakes = list(mistakes)
        lines = [f"line {line}: {message}" for line, message in self.mistakes]
        super().__init__("\n".join(lines))


class EditError(PysarCoreError):
    """The requested edit would leave inconsistent archive data."""


class InUseError(EditError):
    """Removal is blocked by references. item identifies the target and users lists its referring objects."""

    def __init__(self, message: str, *, item: object, users: Sequence[object]) -> None:
        super().__init__(message)
        self.item = item
        self.users = list(users)


class ProtectedError(EditError):
    """Safe mode prohibits the requested edit."""


class NotFoundError(PysarCoreError):
    """A requested resource or archive item is absent."""


class ArgumentError(PysarCoreError):
    """A supplied application argument is outside the operation's accepted values."""


class RenderError(PysarCoreError):
    """The selected sound cannot be rendered from the available resources.

    Attributes:
        stored_path: The path the archive stores for a companion file that wasn't found. None for other failures.
    """

    def __init__(self, message: str, *, stored_path: str | None = None) -> None:
        super().__init__(message)
        self.stored_path = stored_path
