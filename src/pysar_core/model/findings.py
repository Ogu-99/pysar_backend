"""Describe damage found in an archive and the fixes available for it.

A Finding names one defect in plain words. Its Fix says how sure the repair is. Loaders collect findings in a Report
while they read. Strict reports raise on damage and only keep the quirks that read without loss. The findings of an
opened archive stay attached to it until a repair resolves them.
"""

import enum
import weakref
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from pysar_core.errors import PysarCoreError, error_code

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


class Severity(enum.Enum):
    """How much a defect matters. Values match validation's Severity, which loaders can't import."""

    # Data is lost or the game would read it wrongly.
    ERROR = "error"
    # The file differs from what the game's tools write, but nothing is lost.
    WARNING = "warning"


class Certainty(enum.Enum):
    """How a fix knows the right value."""

    # The fix only changes how the data is stored. What the game reads stays the same.
    CERTAIN = "certain"
    # The fix copies lost values from a reference archive, such as the original game file.
    REFERENCE = "reference"
    # The fix infers lost values from other parts of the archive. Only unambiguous inferences are offered.
    GUESS = "guess"


@dataclass(frozen=True, slots=True, eq=False)
class Fix:
    """A repair for one finding.

    Attributes:
        apply: Changes the archive inside an open history edit. Returns a line per changed value.
    """

    description: str
    certainty: Certainty
    apply: Callable[["SoundArchive"], list[str]] = field(repr=False)


@dataclass(frozen=True, slots=True, eq=False)
class Finding:
    """One defect of an archive.

    Attributes:
        kind: A stable identifier of the defect, like "group-load-list-missing".
        items: The affected model items. Empty when the archive could not be opened.
        fix: None when nothing can restore the lost data.
        data: Values that fixes need, such as raw IDs. Not for display.
    """

    kind: str
    message: str
    severity: Severity
    items: tuple[object, ...] = ()
    fix: Fix | None = None
    data: Mapping[str, Any] = field(default_factory=dict, repr=False)


@dataclass(frozen=True, slots=True)
class Change:
    """What a repair changed for one finding."""

    finding: Finding
    description: str


class Report:
    """Collect findings while a file loads.

    A strict report raises the loader's error on damage. A tolerant one records the damage and lets the loader carry
    on with what is intact.
    """

    def __init__(self, *, tolerant: bool = False) -> None:
        self.tolerant = tolerant
        self.findings: list[Finding] = []

    def note(
        self,
        kind: str,
        message: str,
        items: tuple[object, ...] = (),
        *,
        severity: Severity = Severity.WARNING,
        **data: Any,
    ) -> None:
        """Record a defect the loader could read without losing anything the file still holds."""
        self.findings.append(Finding(kind, message, severity, items, data=data))

    def damage(
        self, error: PysarCoreError, kind: str, message: str, items: tuple[object, ...] = (), **data: Any
    ) -> None:
        """Raise error in a strict report. Otherwise record a defect whose data the loader drops.

        Raises:
            PysarCoreError: The given error, unless the report is tolerant.
        """
        if not self.tolerant:
            raise error

        self.note(kind, message, items, severity=Severity.ERROR, **data)


# Plain sentences for error codes, said of the part that failed to read.
_EXPLANATIONS = {
    "truncated": "ends before all of its data",
    "bad-offset": "points outside its data",
    "bad-count": "counts more entries than it can hold",
    "bad-magic": "doesn't start with the signature its format needs",
    "bad-string": "has a broken name",
    "bad-value": "holds a value its format doesn't allow",
    "bad-reference": "refers to something that doesn't exist",
    "missing-section": "lacks a part its format needs",
    "bad-layout": "has parts that overlap or sit out of place",
    "unknown-version": "has a version no known layout reads",
    "unsupported-feature": "uses something pysar_core can't read",
}


def explain(error: BaseException, subject: str | None = None) -> str:
    """Say in a sentence why something can't be read, like "The FAT ends before all of its data."

    The error's message stays the technical detail. Findings keep it in their data under "error".

    Args:
        subject: What failed to read, capitalized. None uses the part the error names, or "It".
    """
    where = getattr(error, "where", None)
    if subject is None:
        subject = where[0].upper() + where[1:] if where else "It"

    reason = _EXPLANATIONS.get(error_code(error), "is damaged")
    return f"{subject} {reason}."


@dataclass(slots=True)
class _Opened:
    # Repairs replace this list through History so undo brings resolved findings back.
    findings: list[Finding]


_opened: "weakref.WeakKeyDictionary[SoundArchive, _Opened]" = weakref.WeakKeyDictionary()


def record_findings(archive: "SoundArchive", findings: list[Finding]) -> None:
    """Attach the findings of loading to the archive. An empty list detaches earlier ones."""
    if findings:
        _opened[archive] = _Opened(list(findings))
    else:
        _opened.pop(archive, None)


def opened_findings(archive: "SoundArchive") -> list[Finding]:
    """Return the findings of loading that no repair has resolved yet."""
    opened = _opened.get(archive)
    return [] if opened is None else list(opened.findings)


def resolve_opened(archive: "SoundArchive", resolved: list[Finding]) -> None:
    """Drop resolved findings of loading through the archive's history."""
    opened = _opened.get(archive)
    if opened is None:
        return

    # diagnose() hands out copies made with dataclasses.replace(), which share the data mapping of the original.
    done = {id(finding.data) for finding in resolved}
    left = [finding for finding in opened.findings if id(finding.data) not in done]
    archive.history.set(opened, "findings", left)
