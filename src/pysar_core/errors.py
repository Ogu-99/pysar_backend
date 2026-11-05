"""Classify failures from parsing and editing sound resources.

PysarCoreError is the common base for errors applications can report to users. FormatError and UnsupportedError can
carry byte offsets. MmlError stores source-line diagnostics and InUseError identifies the objects preventing removal.
"""

from collections.abc import Sequence


class PysarCoreError(Exception):
    """Base for reportable library failures. Binary readers attach the nested field path in struct_path."""

    struct_path: tuple[str | int, ...] = ()


class _LocatedError(PysarCoreError):
    def __init__(self, message: str, *, offset: int | None = None) -> None:
        self.offset = offset
        if offset is not None:
            message = f"{message} (at 0x{offset:X})"

        super().__init__(message)


class FormatError(_LocatedError):
    """The input violates its declared binary format."""


class UnsupportedError(_LocatedError):
    """The input uses a format feature this library cannot preserve."""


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
    """The selected sound cannot be rendered from the available resources."""
