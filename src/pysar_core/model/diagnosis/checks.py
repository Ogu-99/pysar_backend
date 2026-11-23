"""Find damage in the files of an opened NintendoWare archive.

These checks parse files that loading leaves alone, so they only run when a caller asks for a diagnosis. Files that
pysar_core already parsed are skipped. Saving writes them in the usual shape anyway.
"""

import struct
from collections.abc import Iterator
from typing import TYPE_CHECKING

from pysar_core.binary import BinaryReader
from pysar_core.errors import PysarCoreError, UnsupportedError
from pysar_core.formats.nw import bnk, stm, stp
from pysar_core.formats.nw.common import FileHeader
from pysar_core.model.files import SoundFile, StoredFile
from pysar_core.model.findings import Finding, Severity, explain
from pysar_core.model.items import Bank, StreamSound, called
from pysar_core.model.nw.layout import layout_of
from pysar_core.platform import Family

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

NW_FAMILIES = (Family.CTR, Family.CAFE)
# Where NintendoWare file headers keep their byte order mark and their size.
BOM_OFFSET = 4
SIZE_OFFSET = 0x0C
HEADER_SIZE = 0x14
BYTE_ORDERS = {b"\xff\xfe": "<", b"\xfe\xff": ">"}
# Files start on 0x20-byte boundaries, so stored sizes can only pick up fewer padding bytes than that.
FILE_ALIGNMENT = 0x20


def file_findings(archive: "SoundArchive") -> list[Finding]:
    """Check the stored files of an NW archive. generic.py checks those of every family."""
    if archive.family not in NW_FAMILIES:
        return []

    findings = [finding for file in _raw_files(archive) if (finding := _padding(archive, file)) is not None]
    shared: set[int] = set()
    for bank in archive.banks:
        if id(bank.file) not in shared and (finding := _bank_file(bank)) is not None:
            findings.append(finding)

        shared.add(id(bank.file))

    findings += _prefetches(archive)
    findings += _cut_groups(archive)
    return findings


def reference_findings(archive: "SoundArchive", reference: "SoundArchive") -> list[Finding]:
    """Compare an archive with an earlier good copy and report wave archives that only lost their names.

    A wave archive matches the one at the same position when their bytes match up to the size their headers give.
    Tools that invent names for wave archives leave such pairs.
    """
    if len(archive.wave_archives) != len(reference.wave_archives):
        return []

    findings = []
    for number, (wave_archive, original) in enumerate(zip(archive.wave_archives, reference.wave_archives, strict=True)):
        if wave_archive.name == original.name or not _same_contents(wave_archive, original):
            continue

        findings.append(
            Finding(
                "wave-archive-name",
                f"Wave archive {number} is {_called(wave_archive.name)} here and {_called(original.name)} in the "
                "original archive. Its data is the same.",
                Severity.WARNING,
                (wave_archive,),
                data={"name": original.name},
            )
        )

    return findings


def _same_contents(file: StoredFile, original: StoredFile) -> bool:
    if file.is_empty or original.is_empty:
        return file.is_empty and original.is_empty and file.external_path == original.external_path

    data, original_data = file.data, original.data
    size = declared_size(data)
    return size is not None and data[:size] == original_data[: declared_size(original_data)]


def declared_size(data: bytes) -> int | None:
    """Return the size an NW file header declares, or None without such a header."""
    order = BYTE_ORDERS.get(data[BOM_OFFSET : BOM_OFFSET + 2])
    if order is None or len(data) < HEADER_SIZE:
        return None

    size: int = struct.unpack_from(f"{order}I", data, SIZE_OFFSET)[0]
    return size


def _raw_files(archive: "SoundArchive") -> Iterator[StoredFile]:
    for file in [*archive.files, *archive.wave_archives]:
        if not file.is_loaded and not file.is_empty and file.external_path is None:
            yield file


def _padding(archive: "SoundArchive", file: StoredFile) -> Finding | None:
    data = file.data
    size = declared_size(data)
    extra = len(data) - (size or 0)
    if size is None or not 0 < extra < FILE_ALIGNMENT or any(data[size:]):
        return None

    padding = "1 byte" if extra == 1 else f"{extra} bytes"
    return Finding(
        "file-size-padding",
        f"{_file_name(archive, file)} is stored with {padding} of padding counted in its size.",
        Severity.WARNING,
        (file,),
        data={"size": size},
    )


def _bank_file(bank: Bank) -> Finding | None:
    """Report a bank file that doesn't read or marks empty slots with the wrong type. Shared files count once."""
    file = bank.file
    if file is None or file.is_loaded or file.is_empty:
        return None

    try:
        contents = bnk.read(file.raw)
    except PysarCoreError as error:
        return Finding(
            "file-unreadable",
            f"{explain(error, f'The file of {called(bank)}')} It can't play.",
            Severity.ERROR,
            (file, bank),
            data={"detail": str(error)},
        )

    count = contents.layout.untyped_nulls
    if not count:
        return None

    slots, them = ("slot", "it") if count == 1 else ("slots", "them")
    return Finding(
        "bank-null-references",
        f"{called(bank, start=True)} marks {count} empty {slots} with the wrong reference type. The game treats "
        f"{them} as empty.",
        Severity.WARNING,
        (bank,),
    )


def _prefetches(archive: "SoundArchive") -> list[Finding]:
    findings = []
    seen: set[int] = set()
    for sound in archive.sounds:
        if not isinstance(sound, StreamSound):
            continue

        file = sound.prefetch
        if file is None or id(file) in seen or file.is_loaded or file.is_empty:
            continue

        seen.add(id(file))
        findings += _prefetch(archive, file, sound)

    return findings


def read_prefetch(data: bytes) -> tuple[stp.PrefetchStream, str | None]:
    """Read a prefetch file, also when its header names a version the game doesn't read.

    Returns:
        The contents and the version the header names when it differs from the layout that was read.

    Raises:
        PysarCoreError: If no known layout reads the file.
    """
    try:
        return stp.read(data), None
    except UnsupportedError:
        contents, stored_version = _misversioned(data)
        if contents is None:
            raise

        return contents, stored_version


def _prefetch(archive: "SoundArchive", file: SoundFile, sound: StreamSound) -> list[Finding]:
    try:
        contents, stored_version = read_prefetch(file.data)
    except PysarCoreError:
        return []

    findings = []
    if stored_version is not None:
        findings.append(
            Finding(
                "prefetch-version",
                f"The prefetch file of {called(sound)} says version {stored_version} but has the layout of version "
                f"{contents.version}. The game doesn't read version {stored_version}.",
                Severity.ERROR,
                (sound,),
            )
        )

    if contents.moved_samples:
        findings.append(
            Finding(
                "prefetch-sample-layout",
                f"The prefetch file of {called(sound)} keeps its samples away from the table that lists them.",
                Severity.WARNING,
                (sound,),
            )
        )

    stream_checksum = _stream_checksum(archive, sound)
    if stream_checksum is not None and stp.CHECKSUM.available_in(contents.version):
        checksum = contents.info.checksum
        if checksum != stream_checksum:
            findings.append(
                Finding(
                    "prefetch-checksum",
                    f"The prefetch file of {called(sound)} has checksum 0x{checksum:08X} and its stream file "
                    f"0x{stream_checksum:08X}. The game doesn't play the sound.",
                    Severity.ERROR,
                    (sound,),
                )
            )

    return findings


def _stream_checksum(archive: "SoundArchive", sound: StreamSound) -> int | None:
    """Return the checksum a Switch stream file repeats in its prefetch file. None without one or a readable file."""
    from pysar_core.model.sources import file_data

    try:
        stream = stm.read(file_data(archive, sound, None))
    except (PysarCoreError, OSError):
        return None

    return stream.info.checksum if stm.CHECKSUM.available_in(stream.version) else None


def _misversioned(data: bytes) -> tuple[stp.PrefetchStream | None, str | None]:
    """Read a prefetch file whose header names an unknown version when its platform has only one known layout."""
    try:
        header = FileHeader.read(BinaryReader(data), stp.KIND)
    except PysarCoreError:
        return None, None

    supported = stp.PLATFORM_VERSIONS.get(header.platform)
    if supported is None or supported.oldest != supported.newest:
        return None, None

    try:
        return stp.read(data, as_version=supported.newest), str(header.version)
    except PysarCoreError:
        return None, None


def _cut_groups(archive: "SoundArchive") -> list[Finding]:
    """Report groups that the archive ends before when no separate group file supplied them."""
    findings = []
    for cut in layout_of(archive).cut_groups:
        group = cut.group
        if group.external_path is not None:
            continue

        lost = [file for file, _, _ in cut.files if file.is_empty]
        count = f" and {len(lost)} of its files are lost" if len(lost) > 1 else ""
        if len(lost) == 1:
            count = " and a file it holds is lost"

        findings.append(
            Finding(
                "group-file-missing",
                f"The archive ends before {called(group)} and no separate file holds the group. What it loads is "
                f"unknown{count}.",
                Severity.ERROR,
                (group,),
            )
        )

    return findings


def _file_name(archive: "SoundArchive", file: StoredFile) -> str:
    if getattr(file, "name", None):
        return called(file, start=True)

    for bank in archive.banks:
        if bank.file is file and bank.name:
            return f"The file of {called(bank)}"

    for sound in archive.sounds:
        if sound.file is file and sound.name:
            return f"The file of {called(sound)}"

    return "A file"


def _called(name: str | None) -> str:
    """Name a wave archive in a finding. Some have no name."""
    return "unnamed" if name is None else f"named {name}"
