"""Find damage in sound archives and repair what the evidence allows.

Other tools, bad edits and broken copies leave archives that the game's own tools would never write. diagnose() lists
the defects of an opened archive. diagnose_file() also reads files that fail to open, skipping what it can't read.
It takes archives on their own, in folders, inside DS ROMs and inside containers. repair() applies the chosen fixes as
one undoable edit. Saving afterwards writes a file in the usual layout.

Every Finding says whether its fix is certain, needs a reference archive or is a guess. A reference archive is an
earlier good copy of the same archive, like the game's original. Passing one to diagnose() offers fixes that restore
lost values from it. repair() applies guesses only when the caller passes them explicitly.

    >>> diagnosis = diagnose_file("Sound.bfsar", reference=original)
    >>> changes = repair(diagnosis.archive, reference=original)

Opening already reads the defects that lose nothing, like an unusual location type, and keeps their findings with
the archive. Every family gets the checks in generic.py. NintendoWare archives of the 3DS, Wii U and Switch also get
the checks in checks.py.
"""

import struct
from dataclasses import dataclass, replace

from pysar_core.binary import Buffer
from pysar_core.errors import ArgumentError, FormatError, ProtectedError, PysarCoreError, error_code
from pysar_core.filesystem import FileSource
from pysar_core.formats import FileKind, yaz0
from pysar_core.formats.detection import detect
from pysar_core.formats.support import Target
from pysar_core.game_audio.alto.collections import load_audio_collection
from pysar_core.model.archive import SoundArchive
from pysar_core.model.diagnosis.checks import NW_FAMILIES, declared_size, file_findings, reference_findings
from pysar_core.model.diagnosis.fixes import fix_for
from pysar_core.model.diagnosis.generic import generic_findings
from pysar_core.model.diagnosis.sources import Located, Unlocated, locate
from pysar_core.model.families import archive_format, attach_companions
from pysar_core.model.findings import (
    Certainty,
    Change,
    Finding,
    Fix,
    Severity,
    explain,
    opened_findings,
    record_findings,
    resolve_opened,
)
from pysar_core.model.group_files import attach_group_files

__all__ = ["Certainty", "Change", "Diagnosis", "Finding", "Fix", "Severity", "diagnose", "diagnose_file", "repair"]


@dataclass(frozen=True, slots=True)
class Diagnosis:
    """The findings of a file and the archive read from it.

    Attributes:
        archive: The archive with what could be read. None when nothing usable remains.
    """

    findings: list[Finding]
    archive: SoundArchive | None


def diagnose(archive: SoundArchive, reference: SoundArchive | None = None) -> list[Finding]:
    """List the defects of an opened archive with the best fix for each.

    Args:
        reference: An earlier good copy of the archive. Lost values that it holds get fixes that copy them.
    """
    found = [*opened_findings(archive), *file_findings(archive)]
    found += generic_findings(archive, {id(item) for finding in found for item in finding.items})
    if reference is not None and archive.family is reference.family and archive.family in NW_FAMILIES:
        found += reference_findings(archive, reference)

    return [replace(finding, fix=fix_for(archive, finding, reference)) for finding in found]


def diagnose_file(
    source: FileSource | Buffer, *, reference: SoundArchive | None = None, inner: str | None = None
) -> Diagnosis:
    """Read a file past its damage and list its defects.

    Use it when opening fails or when a user asks to check a file. Damage never raises. It becomes findings, and what
    can be read becomes the archive. An archive inside a ROM or container keeps opened_from like one open() returns,
    so saving it into its container works the usual way.

    Args:
        source: An archive file, an archive folder, a DS ROM, a container or their bytes.
        inner: The name of the archive inside a ROM or container, like Container.sound_archive() takes. None picks
            the only one.

    Raises:
        NotFoundError: If a path doesn't exist, a folder holds no archive or inner names no archive.
        ArgumentError: If a ROM or container holds more than one archive and inner is None.
    """
    try:
        located = locate(source, inner)
    except Unlocated as unlocated:
        return Diagnosis(unlocated.findings, None)

    try:
        archive = _tolerant_archive(located)
    except READ_ERRORS as error:
        return Diagnosis([*located.findings, _unreadable(located.data, error)], None)

    if located.findings:
        record_findings(archive, [*located.findings, *opened_findings(archive)])

    return Diagnosis(diagnose(archive, reference), archive)


def repair(
    archive: SoundArchive, findings: list[Finding] | None = None, reference: SoundArchive | None = None
) -> list[Change]:
    """Apply fixes as one undoable edit named like "Repair 4 problems".

    Safe mode allows certain fixes and fixes from a reference archive. The first only change how data is stored. The
    second bring back the game's own values. Guesses could change what the game does, so safe mode refuses them.

    Args:
        findings: Findings from diagnose() with the same reference. None applies every certain and reference fix.
            Guesses apply only when passed here.
        reference: The reference archive, needed when findings is None.

    Returns:
        What changed, a line per value. Empty when nothing needed a fix.

    Raises:
        ArgumentError: If a finding has no fix.
        ProtectedError: If safe mode is on and a fix is a guess.
    """
    if findings is None:
        findings = [
            finding
            for finding in diagnose(archive, reference)
            if finding.fix is not None and finding.fix.certainty is not Certainty.GUESS
        ]

    fixes = []
    for finding in findings:
        if finding.fix is None:
            raise ArgumentError(f"finding {finding.kind!r} has no fix: {finding.message}")

        fixes.append((finding, finding.fix))

    if not fixes:
        return []

    guesses = [finding.kind for finding, fix in fixes if fix.certainty is Certainty.GUESS]
    if guesses and archive.safe_mode:
        raise ProtectedError(f"safe mode doesn't allow guessed repairs: {', '.join(sorted(set(guesses)))}")

    count = len(fixes)
    description = f"Repair {count} problem" if count == 1 else f"Repair {count} problems"
    changes = []
    was_safe = archive.safe_mode
    archive.safe_mode = False
    try:
        with archive.history.edit(description):
            for finding, fix in fixes:
                changes += [Change(finding, line) for line in fix.apply(archive)]

            resolve_opened(archive, findings)
    finally:
        archive.safe_mode = was_safe

    return changes


# Readers fed damaged data can fail in ways their own checks don't foresee. diagnose_file() promises not to raise for
# damaged input, so these become an "unreadable" finding too.
READ_ERRORS = (PysarCoreError, ValueError, IndexError, KeyError, OverflowError, struct.error, RecursionError)


def _tolerant_archive(located: Located) -> SoundArchive:
    if located.alto is not None:
        return load_audio_collection(located.alto, tolerant=True)

    data = located.data
    detected = detect(yaz0.decompress(data) if yaz0.is_yaz0(data) else data)
    if detected.kind is not FileKind.SOUND_ARCHIVE:
        raise FormatError(f"expected a sound archive, got file signature {detected.magic!r}", code="bad-magic")

    archive = SoundArchive(Target.newest(detected.platform, detected.family))
    archive_format(detected.family, detected.platform).load(archive, data, tolerant=True)
    archive.path = located.path
    archive.opened_from = located.inside
    attach_group_files(archive)
    try:
        attach_companions(archive)
    except PysarCoreError as error:
        record_findings(archive, [*opened_findings(archive), _companions_unreadable(error)])

    return archive


def _companions_unreadable(error: PysarCoreError) -> Finding:
    return Finding(
        "companion-unreadable",
        f"{explain(error, 'A file beside the archive')} What it holds can't play.",
        Severity.ERROR,
        data={"detail": str(error), "code": error_code(error)},
    )


def _unreadable(data: memoryview, error: BaseException) -> Finding:
    size = declared_size(bytes(data[:0x14]))
    if size is not None and size > len(data):
        message = f"The archive ends after {len(data)} bytes but its header says {size}. What is left can't be read."
    elif getattr(error, "where", None):
        message = f"{explain(error)} Nothing else in the archive can be read without it."
    else:
        message = f"{explain(error, 'The archive')} Nothing in it can be read."

    return Finding("unreadable", message, Severity.ERROR, data={"detail": str(error), "code": error_code(error)})
