"""Find damage that any archive family can have.

These checks run on every opened archive in addition to the family's own: duplicate names, embedded files that don't
read or end early, and for JAudio the wave archives its wave systems name but that aren't on disk. Files that loading
already reported are skipped.

Wii files also get a check of their block sizes. Some tools leave the padding
after a block out of the block's own size. Wii wave archives get a check of
where their waves say their samples are.
"""

from collections import Counter, defaultdict
from collections.abc import Iterator
from typing import TYPE_CHECKING

from pysar_core.errors import PysarCoreError
from pysar_core.formats import FileKind
from pysar_core.formats.detection import detect
from pysar_core.formats.nw4r import file_layout, rwar
from pysar_core.model.diagnosis.checks import NW_FAMILIES
from pysar_core.model.files import RawWaveData, StoredFile, WaveArchive
from pysar_core.model.findings import Finding, Severity, explain
from pysar_core.model.items import Bank, SoundSet, called
from pysar_core.platform import Family

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

# Lists whose items the game finds by name, with the word for one item.
NAMED_LISTS = {
    "sounds": "sound",
    "banks": "bank",
    "wave_archives": "wave archive",
    "players": "player",
    "groups": "group",
    "sound_sets": "sound set",
}
# Small files are parsed in full. Others only have their header checked.
PARSED_KINDS = (FileKind.BANK, FileKind.WAVE_SOUND, FileKind.SEQUENCE)
JAUDIO_FAMILIES = (Family.JAUDIO1, Family.JAUDIO2)


def generic_findings(archive: "SoundArchive", reported: set[int]) -> list[Finding]:
    """Run the checks every family gets.

    Args:
        reported: IDs of the items other findings are about. Their files aren't checked again.
    """
    findings = _duplicate_names(archive)
    users = _users(archive)
    # checks.py parses the banks of NW archives already.
    parsed = PARSED_KINDS if archive.family not in NW_FAMILIES else tuple(set(PARSED_KINDS) - {FileKind.BANK})
    for file in _embedded_files(archive):
        if id(file) not in reported:
            findings += _file(file, users.get(id(file), []), parsed)

    if archive.family in JAUDIO_FAMILIES:
        findings += _missing_wave_archives(archive)

    if archive.family is Family.NW4R:
        findings += _mislocated_waves(archive, reported)

    return findings


def _mislocated_waves(archive: "SoundArchive", reported: set[int]) -> list[Finding]:
    """Report Wii wave archives with waves whose data location points away from their samples.

    The game follows the location, so it plays such a wave from the wrong
    place. The samples themselves are in the wave's DATA block.
    """
    users: defaultdict[int, list[object]] = defaultdict(list)
    for item in [*archive.banks, *archive.sounds]:
        wave_archive = getattr(item.file, "wave_archive", None)
        if wave_archive is not None:
            users[id(wave_archive)].append(item)

    findings = []
    for file in _embedded_files(archive):
        if not isinstance(file, WaveArchive) or id(file) in reported:
            continue

        try:
            count = len(rwar.mislocated_waves(file.raw))
        except PysarCoreError:
            continue

        if not count:
            continue

        played_by = users.get(id(file), [])
        subject = f"The wave archive of {called(played_by[0])}" if played_by else "A wave archive"
        waves, their, them = ("1 wave", "its", "it") if count == 1 else (f"{count} waves", "their", "them")
        findings.append(
            Finding(
                "wave-data-location",
                f"{subject} has {waves} with a data location that points away from {their} samples. "
                f"The game plays {them} from the wrong place.",
                Severity.ERROR,
                (file, *played_by),
                data={"waves": count},
            )
        )

    return findings


def _duplicate_names(archive: "SoundArchive") -> list[Finding]:
    findings = []
    for name, noun in NAMED_LISTS.items():
        items = getattr(archive, name)
        counts = Counter(item.name for item in items if item.name is not None)
        for duplicate, count in counts.items():
            if count < 2:
                continue

            same = tuple(item for item in items if item.name == duplicate)
            findings.append(
                Finding(
                    "duplicate-name",
                    f"{count} {noun}s are named {duplicate}. The game finds only one of them by that name.",
                    Severity.WARNING,
                    same,
                    data={"list": name},
                )
            )

    return findings


def _embedded_files(archive: "SoundArchive") -> Iterator[StoredFile]:
    seen: set[int] = set()
    for file in [*archive.files, *archive.wave_archives]:
        if id(file) in seen or isinstance(file, RawWaveData):
            continue

        seen.add(id(file))
        if not file.is_loaded and not file.is_empty and file.external_path is None and file.declared is None:
            yield file


def _file(file: StoredFile, users: list[object], parsed: tuple[FileKind, ...]) -> list[Finding]:
    subject = _subject(file, users)
    try:
        detected = detect(file.raw)
        if detected.kind in parsed:
            file.peek_contents()
    except PysarCoreError as error:
        return [
            Finding(
                "file-unreadable",
                f"{explain(error, subject)} {_consequence(users)}",
                Severity.ERROR,
                (file, *users),
                data={"detail": str(error)},
            )
        ]

    missing = detected.file_size - file.size
    if missing > 0:
        return [
            Finding(
                "file-truncated",
                f"{subject} ends {missing} bytes before the size its header gives. {_consequence(users)}",
                Severity.ERROR,
                (file, *users),
            )
        ]

    if detected.family is Family.NW4R and file_layout.blocks_with_uncounted_padding(file.raw):
        return [
            Finding(
                "block-size-padding",
                f"{subject} has padding that its blocks leave out of their own sizes. The game reads it as it is.",
                Severity.WARNING,
                (file, *users),
            )
        ]

    return []


def _users(archive: "SoundArchive") -> dict[int, list[object]]:
    """Map files to the items that play them."""
    users: defaultdict[int, list[object]] = defaultdict(list)
    for item in [*archive.banks, *archive.sounds, *archive.sound_sets]:
        for name in ("file", "prefetch"):
            file = getattr(item, name, None)
            if file is not None:
                users[id(file)].append(item)

    return users


def _subject(file: StoredFile, users: list[object]) -> str:
    if getattr(file, "name", None):
        return called(file, start=True)

    if users:
        return f"The file of {called(users[0])}"

    return "A file"


def _consequence(users: list[object]) -> str:
    if any(isinstance(user, Bank | SoundSet) for user in users) or len(users) > 1:
        return "What uses it can't play."

    return "It can't play." if users else "Nothing uses it."


def _missing_wave_archives(archive: "SoundArchive") -> list[Finding]:
    """Report JAudio wave archives that wave systems name but no folder holds."""
    found = archive.external_files
    if not found.folders:
        return []

    findings = []
    for wave_archive in archive.wave_archives:
        stored = wave_archive.external_path
        if stored is None or not wave_archive.is_empty or found.find(stored) is not None:
            continue

        findings.append(
            Finding(
                "companion-missing",
                f"{called(wave_archive, start=True)} isn't beside the archive. Banks that use it can't play.",
                Severity.ERROR,
                (wave_archive,),
                data={"stored_path": stored},
            )
        )

    return findings
