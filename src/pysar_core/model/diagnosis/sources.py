"""Find the archive to diagnose inside a file, folder, ROM or container.

locate() unwraps what diagnose_file() is given until it reaches an archive's bytes or an Alto collection to load. A
damaged ROM still gives up its sound archive when a FAT entry holds one, but the archive can't be saved back into it.
Containers and compression must read for their members to be found.
"""

from dataclasses import dataclass, field
from os import PathLike
from pathlib import Path

from pysar_core.binary import BinaryReader, Buffer, view_of
from pysar_core.binary.structs import size_of
from pysar_core.container_files import ContainerKind
from pysar_core.containers import Container, is_container
from pysar_core.errors import ArgumentError, NotFoundError, PysarCoreError
from pysar_core.filesystem import ContainedPath, FileSource, is_system_file
from pysar_core.formats import bars, lz, nds, yaz0, zstd
from pysar_core.formats.nds.rom import FileEntry, RomHeader
from pysar_core.model.families import root_in
from pysar_core.model.findings import Finding, Severity, explain
from pysar_core.platform import ByteOrder

ALTO_SUFFIXES = (".bars", ".bars.zs", ".bwav")
# A damaged ROM's FAT is searched for sound archives up to this many entries.
MAX_SCANNED_ENTRIES = 0x10000


@dataclass(slots=True)
class Located:
    """An archive found in what diagnose_file() was given.

    Attributes:
        data: The archive's bytes. Empty for an Alto collection.
        path: The archive's own path, used to find companion files. None inside a ROM or container.
        inside: Where the archive sits in a ROM or container that can take it back when saved.
        alto: A folder or resource to load as an Alto collection instead of data.
        findings: Defects of the ROM or container.
    """

    data: memoryview
    path: Path | None = None
    inside: ContainedPath | None = None
    alto: Path | None = None
    findings: list[Finding] = field(default_factory=list)


class Unlocated(Exception):
    """Nothing usable was found. findings says why."""

    def __init__(self, findings: list[Finding]) -> None:
        super().__init__(findings[0].message)
        self.findings = findings


def locate(source: FileSource | Buffer, inner: str | None) -> Located:
    """Find the archive in source.

    Raises:
        NotFoundError: If a path doesn't exist, a folder holds no archive or inner names no member.
        ArgumentError: If a ROM or container holds more than one archive and inner is None.
        Unlocated: If damage leaves no archive to read.
    """
    if not isinstance(source, str | PathLike):
        data = view_of(source).cast("B")
        return _unwrapped(data if isinstance(source, memoryview) else memoryview(bytes(data)), None, inner)

    path = Path(source)
    if path.is_dir():
        root = root_in(path)
        if root is not None:
            return _unwrapped(memoryview(root.read_bytes()), root, inner)

        if any(each.name.lower().endswith(ALTO_SUFFIXES) and not is_system_file(each.name) for each in path.rglob("*")):
            return Located(memoryview(b""), path, alto=path)

        raise NotFoundError(f"folder {str(path)!r} contains no sound archive")

    if not path.is_file():
        raise NotFoundError(f"file not found: {str(path)!r}")

    return _unwrapped(memoryview(path.read_bytes()), path, inner)


def _unwrapped(data: memoryview, path: Path | None, inner: str | None) -> Located:
    if nds.is_nds(data):
        return _in_rom(data, path, inner)

    if is_container(data):
        return _in_container(data, path, inner)

    if zstd.is_zstd(data) or yaz0.is_yaz0(data):
        decompress = zstd.decompress if zstd.is_zstd(data) else yaz0.decompress
        try:
            unpacked = memoryview(decompress(data))
        except PysarCoreError as error:
            raise Unlocated([_unreadable("The compressed data", error)]) from error

        if path is not None and _is_alto_name(path):
            return _alto(path)

        if is_container(unpacked) or nds.is_nds(unpacked):
            return _unwrapped(unpacked, path, inner)

        # Yaz0 sound archives stay compressed. Their family adapter keeps the compression.
        return Located(data if yaz0.is_yaz0(data) else unpacked, path)

    if lz.is_lz(data):
        try:
            unpacked = memoryview(lz.decompress(data))
        except PysarCoreError:
            unpacked = memoryview(b"")

        if is_container(unpacked):
            return _in_container(unpacked, path, inner)

    return Located(data, path)


def _in_container(data: memoryview, path: Path | None, inner: str | None) -> Located:
    try:
        container = Container.read(bytes(data))
    except PysarCoreError as error:
        raise Unlocated([_unreadable("The container", error)]) from error

    if (
        container.kind is ContainerKind.BARS
        and isinstance(container.contents, bars.Bars)
        and container.contents.version == bars.SWITCH_VERSION
        and path is not None
    ):
        return _alto(path)

    container.path = path
    name = _member(container.sound_archives, inner, container.kind.value)
    member = memoryview(container.data(name))
    if is_container(member) or nds.is_nds(member):
        return _unwrapped(member, None, None)

    return Located(member, inside=None if path is None else ContainedPath(path, name))


def _in_rom(data: memoryview, path: Path | None, inner: str | None) -> Located:
    try:
        rom = nds.read(data)
    except PysarCoreError as error:
        return _scanned(data, error)

    name = _member(rom.sound_archives, inner, "ROM")
    findings = _overlaps(rom, rom.file_id(name))
    inside = None if path is None else ContainedPath(path, name)
    return Located(memoryview(bytes(rom.file(name))), inside=inside, findings=findings)


def _member(names: list[str], inner: str | None, kind: str) -> str:
    if inner is not None:
        if inner not in names:
            raise NotFoundError(f"{kind} has no sound archive {inner!r} (have: {', '.join(names) or 'none'})")

        return inner

    if not names:
        raise Unlocated([Finding("no-archive", f"The {kind} holds no sound archive.", Severity.ERROR)])

    if len(names) > 1:
        raise ArgumentError(f"{kind} holds {len(names)} sound archives: {names!r}. Pass inner to choose one")

    return names[0]


def _overlaps(rom: nds.Rom, file_id: int) -> list[Finding]:
    start, end = rom.fat[file_id]
    others = [
        number
        for number, (other_start, other_end) in enumerate(rom.fat)
        if number != file_id and other_start < end and start < other_end
    ]
    if not others:
        return []

    return [
        Finding(
            "rom-entry-overlap",
            f"The archive's place in the ROM overlaps {_other_files(len(others))}.",
            Severity.WARNING,
            data={"files": others},
        )
    ]


def _other_files(count: int) -> str:
    return "another file" if count == 1 else f"{count} other files"


def _scanned(data: memoryview, error: PysarCoreError) -> Located:
    """Find a sound archive in a ROM whose tables don't read by checking the FAT entries for its signature."""
    unread = Finding(
        "container-unreadable",
        f"{explain(error, 'The ROM')} Its archive was found by its signature and can't be saved back into the ROM.",
        Severity.ERROR,
        data={"detail": str(error)},
    )
    reader = BinaryReader(data, ByteOrder.LITTLE)
    try:
        header = RomHeader.read(reader, 0)
    except PysarCoreError:
        raise Unlocated([unread]) from error

    entry_size = size_of(FileEntry)
    count = min(header.fat_size // entry_size, MAX_SCANNED_ENTRIES)
    signature = nds.SOUND_ARCHIVE_SIGNATURE
    for index in range(count):
        offset = header.fat_offset + index * entry_size
        if offset + entry_size > len(data):
            break

        start, end = reader.unpack_at(offset, "II")
        if start < end <= len(data) and bytes(data[start : start + len(signature)]) == signature:
            return Located(memoryview(bytes(data[start:end])), findings=[unread])

    raise Unlocated([unread, Finding("no-archive", "No sound archive was found in the ROM.", Severity.ERROR)])


def _alto(path: Path) -> Located:
    return Located(memoryview(b""), path, alto=path)


def _is_alto_name(path: Path) -> bool:
    return path.name.lower().endswith(ALTO_SUFFIXES)


def _unreadable(subject: str, error: PysarCoreError) -> Finding:
    return Finding(
        "container-unreadable",
        f"{explain(error, subject)} No archive can be read from it.",
        Severity.ERROR,
        data={"detail": str(error)},
    )
