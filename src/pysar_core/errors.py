from collections.abc import Sequence


class PysarCoreError(Exception):
    struct_path: tuple[str | int, ...] = ()


class _LocatedError(PysarCoreError):
    def __init__(self, message: str, *, offset: int | None = None) -> None:
        self.offset = offset
        if offset is not None:
            message = f"{message} (at 0x{offset:X})"

        super().__init__(message)


class FormatError(_LocatedError):
    """Raised for malformed data"""


class UnsupportedError(_LocatedError):
    """Raised for valid data with a version or feature not supported yet"""


class WriteError(PysarCoreError):
    """Raised for data that can't be written i.e. a too large value"""


class MmlError(PysarCoreError):
    """Raised for a malformed MML source. "mistakes" contains its line numbers and error messages."""

    def __init__(self, mistakes: list[tuple[int, str]]) -> None:
        self.mistakes = list(mistakes)
        lines = [f"Line {line}: {message}" for line, message in self.mistakes]
        super().__init__("\n".join(lines))


class EditError(PysarCoreError):
    """Raised for an edit that would leave the archive inconsistent."""


class InUseError(EditError):
    """Raised for removing an item that other items still use.
       Use "users" to obtain the list of the elements using that item."""

    def __init__(self, message: str, *, item: object, users: Sequence[object]) -> None:
        super().__init__(message)
        self.item = item
        self.users = list(users)


class ProtectedError(EditError):
    """Raised for an edit that safe mode refuses"""


class NotFoundError(PysarCoreError):
    """Raised when an element was not found"""


class ArgumentError(PysarCoreError):
    """Raised for invalid arguments"""


class RenderError(PysarCoreError):
    """Raised for sounds that can't play"""
