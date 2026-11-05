"""Lay out Nintendo DS ROM filesystems and executable sections.

write() serializes a Rom model and updates its header ranges. The layout keeps file IDs stable while assigning new
offsets. Filesystem names and allocation tables are written together.
"""

import struct
from dataclasses import dataclass

from pysar_core.binary import Buffer, Parts, align_up, largest_alignment
from pysar_core.binary.structs import offset_of, size_of
from pysar_core.errors import UnsupportedError, WriteError
from pysar_core.formats.nds.rom import DSI_UNIT_FLAG, HEADER_CHECKSUM_FIELD, FileEntry, Rom, RomHeader, crc16
from pysar_core.platform import ByteOrder

CAPACITY_UNIT = 0x20000
MAX_DEVICE_CAPACITY = 12
NAND_UNIT = 0x20000

FILE_ALIGNMENT = 0x200

PADDING = 0xFF

DOWNLOAD_PLAY_MAGIC = b"ac\x01\x00"
DOWNLOAD_PLAY_SIGNATURE_SIZE = 0x88

ICON_TITLE_SIZES = {0x0001: 0x0840, 0x0002: 0x0940, 0x0003: 0x0A40, 0x0103: 0x23C0}
ICON_TITLE_VERSION_SIZE = 2

DEVICE_CAPACITY_FIELD = offset_of(RomHeader, "device_capacity")
TOTAL_USED_ROM_SIZE_FIELD = offset_of(RomHeader, "total_used_rom_size")

_NOT_A_FILE = -1

_Region = tuple[int, int, int]


def replace(rom: Rom, file: str | int, data: Buffer) -> None:
    file_id = rom.file_id(file)
    old = rom.files[file_id]
    rom.files[file_id] = memoryview(bytes(data))
    try:
        changed = rom.changed_files()
        if changed:
            _Planner(rom).plan(changed)
    except (UnsupportedError, WriteError):
        rom.files[file_id] = old
        raise


def write(rom: Rom) -> bytes:
    return bytes(write_parts(rom))


def write_parts(rom: Rom) -> Parts:
    changed = rom.changed_files()
    if not changed:
        return Parts([rom.data])

    layout = _Planner(rom).plan(changed)
    parts: list[Buffer] = []
    position = 0
    for offset, data in layout.patches:
        parts += layout.between(rom.data, position, offset)
        parts.append(data)
        position = offset + len(data)

    parts += layout.between(rom.data, position, layout.size)
    return Parts(parts)


@dataclass(slots=True)
class _Layout:
    patches: list[tuple[int, Buffer]]
    cut: int
    padding: int
    size: int

    def between(self, data: memoryview, start: int, end: int) -> list[Buffer]:
        kept = data[start : max(start, min(end, self.cut))]
        padding = bytes([self.padding]) * max(0, end - max(start, self.cut))
        return [kept, padding]


class _Planner:
    def __init__(self, rom: Rom) -> None:
        if rom.header.unit_code & DSI_UNIT_FLAG:
            raise UnsupportedError("cannot write DSi ROM layouts")

        self.rom = rom
        self.header = rom.header
        self.regions = _regions(rom)
        self.fat = list(rom.fat)
        self.patches: list[tuple[int, Buffer]] = []

        self.vacated: list[tuple[int, int, int]] = []
        self.signature = _download_play_signature(rom)
        self.padding = _padding(rom, len(self.signature))

    def plan(self, changed: list[int]) -> _Layout:
        moved = [file_id for file_id in changed if not self._kept_in_place(file_id)]
        old_end = max((end for _, end, _ in self.regions), default=0)
        end = self._end(set(moved))
        size = len(self.rom.data)
        if not moved and end == old_end:
            self._fill(size)
            self._patch_fat(changed)
            return self._layout(size, PADDING, size)

        if end == old_end:
            end = max(end, self.header.total_used_rom_size)

        used = self._append(moved, end)
        capacity = self._capacity(used + len(self.signature))
        self._fill(end)
        self._patch_fat(changed)
        self._patch_header(used, capacity)
        if self.signature:
            self.patches.append((used, self.signature))

        return self._layout(end, self.padding, self._size(used, capacity))

    def _layout(self, cut: int, padding: int, size: int) -> _Layout:
        patches = [patch for patch in self.patches if len(patch[1])]
        patches.sort(key=lambda patch: patch[0])
        return _Layout(patches, cut, padding, size)

    def _kept_in_place(self, file_id: int) -> bool:
        start, end = self.rom.fat[file_id]
        data = self.rom.files[file_id]
        stop = start + len(data)
        filler = _padding_after(self.rom, self.regions, file_id, self.padding)
        if _collides(self.regions, file_id, start, max(end, stop)):
            if not _collides(self.regions, file_id, start, end):
                self.vacated.append((start, end, filler))

            return False

        self.patches.append((start, data))
        self.vacated.append((stop, end, filler))
        self.fat[file_id] = (start, stop)
        return True

    def _end(self, moved: set[int]) -> int:
        ends = [end for _, end, owner in self.regions if owner == _NOT_A_FILE]
        ends += [end for file_id, (start, end) in enumerate(self.fat) if start < end and file_id not in moved]
        return max(ends, default=0)

    def _append(self, moved: list[int], end: int) -> int:
        alignment = _alignment(self.rom)
        position = end
        for file_id in moved:
            data = self.rom.files[file_id]
            position = align_up(position, alignment)
            self.patches.append((position, data))
            self.fat[file_id] = (position, position + len(data))
            position += len(data)

        return position

    def _capacity(self, needed: int) -> int:
        largest = CAPACITY_UNIT << MAX_DEVICE_CAPACITY
        if needed > largest:
            raise WriteError(f"rom size 0x{needed:X} exceeds the largest DS cartridge size 0x{largest:X}")

        nand_end = self.header.nand_end_of_rom_area * NAND_UNIT
        if nand_end and needed > nand_end:
            raise WriteError(
                f"the ROM would take 0x{needed:X} bytes, more than the 0x{nand_end:X} its NAND memory leaves it"
            )

        capacity = self.header.device_capacity
        while CAPACITY_UNIT << capacity < needed:
            capacity += 1

        return capacity

    def _size(self, used: int, capacity: int) -> int:
        size = len(self.rom.data)
        signature = len(self.signature)
        if size == self.header.total_used_rom_size + signature:
            return used + signature

        if size == CAPACITY_UNIT << self.header.device_capacity:
            return CAPACITY_UNIT << capacity

        return max(size, used + signature)

    def _fill(self, cut: int) -> None:
        for start, end, filler in self.vacated:
            if start < min(end, cut):
                self.patches.append((start, bytes([filler]) * (min(end, cut) - start)))

    def _patch_fat(self, changed: list[int]) -> None:
        for file_id in changed:
            if self.fat[file_id] == self.rom.fat[file_id]:
                continue

            start, end = self.fat[file_id]
            offset = self.header.fat_offset + file_id * size_of(FileEntry)
            entry = FileEntry(start, end).to_bytes(byte_order=ByteOrder.LITTLE)
            self.patches.append((offset, entry))

    def _patch_header(self, used: int, capacity: int) -> None:
        header = self.header
        if (used, capacity) == (header.total_used_rom_size, header.device_capacity):
            return

        changed = bytearray(self.rom.data[:HEADER_CHECKSUM_FIELD])
        changed[DEVICE_CAPACITY_FIELD] = capacity
        struct.pack_into("<I", changed, TOTAL_USED_ROM_SIZE_FIELD, used)
        checksum = struct.pack("<H", crc16(changed))
        self.patches.append((0, bytes(changed) + checksum))


def _regions(rom: Rom) -> list[_Region]:
    header = rom.header
    others = [
        ("header", 0, header.rom_header_size),
        ("ARM9 program", header.arm9_rom_offset, header.arm9_size),
        ("ARM7 program", header.arm7_rom_offset, header.arm7_size),
        ("file name table", header.fnt_offset, header.fnt_size),
        ("file allocation table", header.fat_offset, header.fat_size),
        ("ARM9 overlay table", header.arm9_overlay_offset, header.arm9_overlay_size),
        ("ARM7 overlay table", header.arm7_overlay_offset, header.arm7_overlay_size),
        ("icon and title", header.icon_title_offset, _icon_title_size(rom)),
        ("debug program", header.debug_rom_offset, header.debug_size),
    ]
    regions = []
    for name, start, size in others:
        if not size:
            continue
        if start + size > len(rom.data):
            raise WriteError(f"the ROM's {name} extends past the file")
        regions.append((start, start + size, _NOT_A_FILE))

    regions += [(start, end, file_id) for file_id, (start, end) in enumerate(rom.fat) if start < end]
    return regions


def _icon_title_size(rom: Rom) -> int:
    offset = rom.header.icon_title_offset
    if not offset:
        return 0

    version = rom.data[offset : offset + ICON_TITLE_VERSION_SIZE]
    if len(version) < ICON_TITLE_VERSION_SIZE:
        raise WriteError("the ROM's icon and title header is cut off")

    number = int.from_bytes(version, "little")
    size = ICON_TITLE_SIZES.get(number)
    if size is None:
        raise UnsupportedError(f"cannot rewrite icon and title version {number:#x}")

    return size


def _collides(regions: list[_Region], file_id: int, start: int, end: int) -> bool:
    return any(other_start < end and start < other_end for other_start, other_end, owner in regions if owner != file_id)


def _alignment(rom: Rom) -> int:
    alignments = [largest_alignment(start, FILE_ALIGNMENT) for start, end in rom.fat if start < end]
    return min(alignments, default=FILE_ALIGNMENT)


def _download_play_signature(rom: Rom) -> bytes:
    used = rom.header.total_used_rom_size
    signature = bytes(rom.data[used : used + DOWNLOAD_PLAY_SIGNATURE_SIZE])
    if len(signature) < DOWNLOAD_PLAY_SIGNATURE_SIZE:
        return b""

    return signature if signature.startswith(DOWNLOAD_PLAY_MAGIC) else b""


def _padding(rom: Rom, signature_size: int) -> int:
    if len(rom.data) > rom.header.total_used_rom_size + signature_size:
        return rom.data[-1]

    return PADDING


def _padding_after(rom: Rom, regions: list[_Region], file_id: int, default: int) -> int:
    end = rom.fat[file_id][1]
    following = [start for start, _, owner in regions if owner != file_id and start >= end]
    if following and min(following) > end:
        return rom.data[end]

    return default
