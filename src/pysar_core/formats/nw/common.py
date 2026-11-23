"""Define shared NintendoWare file headers and audio records.

Format readers use these layouts for typed references and optional values. The file header selects byte order and
version before block-specific parsing. DSP records retain codec state for the sound adapters.
"""

import enum
import struct
from collections.abc import Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Annotated, Any, ClassVar, Self, TypeVar

from pysar_core.binary import BinaryReader, BinaryWriter, Slot, align_up
from pysar_core.binary.structs import Padding, Struct, s16, s32, size_of, u8, u16, u32
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats import FileKind
from pysar_core.platform import ByteOrder, Family, Platform
from pysar_core.versions import Version, VersionRange

FILE_HEADER_SIZE = 0x14
HEADER_ALIGNMENT = 0x20
BLOCK_HEADER_SIZE = 8

BLOCK_ALIGNMENT = 0x20

NULL_TYPE = 0
NULL_OFFSET = -1
NULL_SIZE = 0xFFFFFFFF

INVALID_ID = 0xFFFFFFFF

V = TypeVar("V")


def of_platform(table: Mapping[Platform, V], platform: Platform) -> V:
    if platform not in table:
        raise UnsupportedError(f"unsupported NintendoWare platform {platform.value!r}")

    return table[platform]


def family_of(platform: Platform) -> Family:
    family = platform.sdk_family
    if family is None:
        raise ValueError(f"platform {platform.value!r} has no NintendoWare sound files")

    return family


AUX_BUSES = {Platform.THREE_DS: 2, Platform.WII_U: 3, Platform.SWITCH: 3}
SHARED_AUX_BUSES = min(AUX_BUSES.values())


class ElementType(enum.IntEnum):
    TABLE_EMBEDDING = 0x0100
    TABLE_REFERENCE = 0x0101
    TABLE_SIZED_REFERENCE = 0x0102

    PARAM_3D = 0x0200
    PARAM_SENDS = 0x0201
    PARAM_ENVELOPE = 0x0202
    PARAM_ADSHR = 0x0203

    CODEC_DSP_ADPCM = 0x0300
    CODEC_IMA_ADPCM = 0x0301

    BYTE_STREAM = 0x1F00
    STRING = 0x1F01

    SAR_STRING_BLOCK = 0x2000
    SAR_INFO_BLOCK = 0x2001
    SAR_FILE_BLOCK = 0x2002
    SAR_SOUND_TABLE = 0x2100
    SAR_BANK_TABLE = 0x2101
    SAR_PLAYER_TABLE = 0x2102
    SAR_WAVE_ARCHIVE_TABLE = 0x2103
    SAR_SOUND_GROUP_TABLE = 0x2104
    SAR_GROUP_TABLE = 0x2105
    SAR_FILE_TABLE = 0x2106
    SAR_SOUND_INFO = 0x2200
    SAR_STREAM_SOUND_INFO = 0x2201
    SAR_WAVE_SOUND_INFO = 0x2202
    SAR_SEQUENCE_SOUND_INFO = 0x2203
    SAR_SOUND_GROUP_INFO = 0x2204
    SAR_WAVE_SOUND_GROUP_INFO = 0x2205
    SAR_BANK_INFO = 0x2206
    SAR_WAVE_ARCHIVE_INFO = 0x2207
    SAR_GROUP_INFO = 0x2208
    SAR_PLAYER_INFO = 0x2209
    SAR_FILE_INFO = 0x220A
    SAR_SOUND_ARCHIVE_PLAYER_INFO = 0x220B
    SAR_INTERNAL_FILE_INFO = 0x220C
    SAR_EXTERNAL_FILE_INFO = 0x220D
    SAR_STREAM_TRACK_INFO = 0x220E
    SAR_SEND_INFO = 0x220F
    SAR_STREAM_EXTENSION_INFO = 0x2210
    SAR_STRING_TABLE = 0x2400
    SAR_PATRICIA_TREE = 0x2401

    STM_INFO_BLOCK = 0x4000
    STM_SEEK_BLOCK = 0x4001
    STM_DATA_BLOCK = 0x4002
    STM_REGION_BLOCK = 0x4003
    STM_PREFETCH_DATA_BLOCK = 0x4004
    STM_STREAM_INFO = 0x4100
    STM_TRACK_INFO = 0x4101
    STM_CHANNEL_INFO = 0x4102
    STM_REGION_INFO = 0x4103

    WSD_WAVE_SOUND_DATA = 0x4900
    WSD_WAVE_SOUND_INFO = 0x4901
    WSD_NOTE_INFO = 0x4902
    WSD_TRACK_INFO = 0x4903
    WSD_NOTE_EVENT = 0x4904

    SEQ_DATA_BLOCK = 0x5000
    SEQ_LABEL_BLOCK = 0x5001
    SEQ_LABEL_INFO = 0x5100

    BNK_INFO_BLOCK = 0x5800
    BNK_INSTRUMENT = 0x5900
    BNK_KEY_REGION = 0x5901
    BNK_VELOCITY_REGION = 0x5902
    BNK_NULL = 0x5903
    BNK_DIRECT_TABLE = 0x6000
    BNK_RANGE_TABLE = 0x6001
    BNK_INDEX_TABLE = 0x6002

    # Wave-sound INFO blocks reuse the stream INFO type code.
    WAR_INFO_BLOCK = 0x6800
    WAR_FILE_BLOCK = 0x6801

    WAV_INFO_BLOCK = 0x7000
    WAV_DATA_BLOCK = 0x7001
    WAV_CHANNEL_INFO = 0x7100

    GRP_INFO_BLOCK = 0x7800
    GRP_FILE_BLOCK = 0x7801
    GRP_INFX_BLOCK = 0x7802
    GRP_ITEM_INFO = 0x7900
    GRP_ITEM_INFO_EX = 0x7901

    ASD_DATA_BLOCK = 0x8000
    ASD_EVENT_INFO = 0x8100


class ItemType(enum.IntEnum):
    SOUND = 1
    SOUND_GROUP = 2
    BANK = 3
    PLAYER = 4
    WAVE_ARCHIVE = 5
    GROUP = 6


ITEM_TYPE_SHIFT = 24
ITEM_INDEX_MASK = (1 << ITEM_TYPE_SHIFT) - 1


def make_item_id(item_type: ItemType, index: int) -> int:
    return item_type << ITEM_TYPE_SHIFT | index


def split_item_id(item_id: int) -> tuple[ItemType, int] | None:
    if item_id == INVALID_ID:
        return None

    kind = item_id >> ITEM_TYPE_SHIFT
    try:
        item_type = ItemType(kind)
    except ValueError as error:
        raise FormatError(f"unknown kind of item 0x{kind:02X}", code="bad-value") from error

    return item_type, item_id & ITEM_INDEX_MASK


U32_SIZE = struct.calcsize("<I")
TABLE_COUNT_SIZE = U32_SIZE
REFERENCE_FORMAT = "H2xi"
SIZED_REFERENCE_FORMAT = "H2xiI"


class Reference(Struct, size=8):
    type_id: u16 = NULL_TYPE
    padding = Padding(2)
    offset: s32 = NULL_OFFSET

    @property
    def is_null(self) -> bool:
        return self.offset == NULL_OFFSET

    def resolve(self, base: int) -> int | None:
        return None if self.is_null else base + self.offset

    def target(self, base: int, type_id: int | None = None) -> int:
        position = self.resolve(base)
        if position is None:
            raise FormatError("a reference is null", offset=base, code="bad-offset")

        if type_id is not None and self.type_id != type_id:
            raise FormatError(
                f"expected a reference of type 0x{type_id:04X}, got 0x{self.type_id:04X}", offset=base, code="bad-value"
            )

        return position


class SizedReference(Struct, size=12):
    type_id: u16 = NULL_TYPE
    padding = Padding(2)
    offset: s32 = NULL_OFFSET
    size: u32 = NULL_SIZE

    @property
    def is_null(self) -> bool:
        return self.offset == NULL_OFFSET

    @property
    def is_empty(self) -> bool:
        return (self.type_id, self.offset, self.size) == (NULL_TYPE, 0, 0)

    def resolve(self, base: int) -> int | None:
        return None if self.is_null else base + self.offset


def reserve_reference(writer: BinaryWriter) -> Slot:
    slot = Slot(writer.pos, REFERENCE_FORMAT)
    Reference().write(writer)
    return slot


def point_reference(writer: BinaryWriter, slot: Slot, type_id: int, base: int) -> None:
    writer.fill(slot, type_id, writer.pos - base)


def reserve_sized_reference(writer: BinaryWriter) -> Slot:
    slot = Slot(writer.pos, SIZED_REFERENCE_FORMAT)
    SizedReference().write(writer)
    return slot


def point_sized_reference(writer: BinaryWriter, slot: Slot, type_id: int, base: int, target: int, size: int) -> None:
    writer.fill(slot, type_id, target - base, size)


def read_reference_table(reader: BinaryReader, offset: int) -> list[Reference]:
    return [Reference.read(reader, position) for position in _table(reader, offset, size_of(Reference))]


def read_sized_reference_table(reader: BinaryReader, offset: int) -> list[SizedReference]:
    return [SizedReference.read(reader, position) for position in _table(reader, offset, size_of(SizedReference))]


def read_u32_table(reader: BinaryReader, offset: int) -> list[int]:
    positions = _table(reader, offset, U32_SIZE)
    return [reader.u32_at(position) for position in positions]


def _table(reader: BinaryReader, offset: int, item_size: int) -> range:
    count = reader.u32_at(offset)
    first = offset + TABLE_COUNT_SIZE
    reader.check(first, count * item_size)
    return range(first, first + count * item_size, item_size)


class DspAdpcmParam(Struct):
    coef: Annotated[tuple[s16, ...], 16] = (0,) * 16
    pred_scale: u16 = 0
    yn1: s16 = 0
    yn2: s16 = 0


class DspAdpcmLoopParam(Struct):
    loop_pred_scale: u16 = 0
    loop_yn1: s16 = 0
    loop_yn2: s16 = 0


class DspAdpcmInfo(Struct, size=0x2E):
    TYPE: ClassVar[int] = ElementType.CODEC_DSP_ADPCM

    param: DspAdpcmParam = field(default_factory=DspAdpcmParam)
    loop_param: DspAdpcmLoopParam = field(default_factory=DspAdpcmLoopParam)
    padding = Padding(2)


class ImaAdpcmContext(Struct):
    data: s16 = 0
    table_index: u8 = 0
    padding = Padding(1)


class ImaAdpcmInfo(Struct, size=8):
    TYPE: ClassVar[int] = ElementType.CODEC_IMA_ADPCM

    context: ImaAdpcmContext = field(default_factory=ImaAdpcmContext)
    loop_context: ImaAdpcmContext = field(default_factory=ImaAdpcmContext)


OPTION_SIZE = 4
MASK_BITS = 32

PACKED_BYTES = range(-0x80, 0x100)
BYTE_VALUES = 0x100

E = TypeVar("E", bound=enum.IntEnum)
B = TypeVar("B", bound=int)


def read_bit_flags(reader: BinaryReader, offset: int) -> dict[int, int]:
    mask = reader.u32_at(offset)
    bits = [bit for bit in range(MASK_BITS) if mask >> bit & 1]
    values = reader.unpack_at(offset + OPTION_SIZE, f"{len(bits)}I")
    return dict(zip(bits, values, strict=True))


def unpack_bytes(value: int) -> tuple[int, int, int, int]:
    first, second, third, fourth = value.to_bytes(OPTION_SIZE, "little")
    return first, second, third, fourth


def float_of(raw: int) -> float:
    value: float = struct.unpack("<f", struct.pack("<I", raw))[0]
    return value


def raw_of(value: float) -> int:
    raw: int = struct.unpack("<I", struct.pack("<f", value))[0]
    return raw


def packed_value(*values: int) -> int:
    for value in values:
        if value not in PACKED_BYTES:
            raise WriteError(f"value {value!r} is outside the byte range 0..255")

    stored = bytes(value % BYTE_VALUES for value in values)
    return int.from_bytes(stored, "little")


def pan_of(value: int) -> tuple[int, int]:
    pan, surround_pan, _, _ = unpack_bytes(value)
    return pan, int.from_bytes(bytes([surround_pan]), signed=True)


def options_of(option_type: type[E], values: Mapping[int, int], offset: int) -> frozenset[E]:
    known = {option.value for option in option_type}
    unknown = sorted(set(values) - known)
    if unknown:
        raise UnsupportedError(f"unsupported {option_type.__name__} value {unknown[0]!r}", offset=offset)

    return frozenset(option_type(bit) for bit in values)


def check_unstored(item: Any, fields: Mapping[E, tuple[str, ...]]) -> None:
    default = type(item)()
    for option, names in fields.items():
        if option in item.options:
            continue

        for name in names:
            if getattr(item, name) != getattr(default, name):
                raise WriteError(f"cannot store {type(item).__name__}.{name} without option {option.name}")


def needed_options(item: Any, fields: Mapping[E, tuple[str, ...]]) -> frozenset[E]:
    """Return the options that the item's settings need because they differ from the defaults."""
    default = type(item)()
    return frozenset(
        option
        for option, names in fields.items()
        if any(getattr(item, name) != getattr(default, name) for name in names)
    )


def write_bit_flags(writer: BinaryWriter, values: Mapping[B, int]) -> dict[B, Slot]:
    mask = 0
    for bit in values:
        if not 0 <= bit < MASK_BITS:
            raise WriteError(f"bit {bit} doesn't fit into the mask of optional values")

        mask |= 1 << bit

    writer.u32(mask)

    slots: dict[B, Slot] = {}
    for bit in sorted(values):
        slots[bit] = Slot(writer.pos, "I")
        writer.u32(values[bit])

    return slots


@dataclass(slots=True)
class FileHeader:
    magic: str
    platform: Platform
    header_size: int
    version: Version
    file_size: int
    blocks: list[SizedReference]

    @property
    def family(self) -> Family:
        return family_of(self.platform)

    @property
    def byte_order(self) -> ByteOrder:
        return self.platform.byte_order

    @classmethod
    def read(cls, reader: BinaryReader, kind: str, *, unstored: int = 0) -> Self:
        reader.seek(0)
        magic = reader.magic()
        if magic[1:] != kind or magic[0] not in "CF":
            raise FormatError(
                f"expected a C{kind} or F{kind} file, got {magic!r}",
                offset=0,
                code="bad-magic",
                where="the file header",
            )

        family = Family.from_letter(magic[0])
        try:
            reader.byte_order = ByteOrder.from_bom(reader.bytes(2))
            platform = Platform.from_family(family, reader.byte_order)
        except ValueError as error:
            raise FormatError(
                f"cannot read byte order or version for {magic!r}", offset=4, code="bad-magic", where="the file header"
            ) from error

        header_size, raw_version, file_size, block_count = reader.unpack("HIIH2x")
        if file_size > reader.size + unstored:
            raise FormatError(
                f"the {magic} file is cut off: expected 0x{file_size:X} bytes, got 0x{reader.size:X}", code="truncated"
            )

        block_size = size_of(SizedReference)
        if FILE_HEADER_SIZE + block_count * block_size > header_size:
            raise FormatError(
                f"{magic.lower()} header size 0x{header_size:X} cannot hold {block_count} block references",
                code="bad-count",
                where="the file header",
            )

        blocks = [SizedReference.read(reader, FILE_HEADER_SIZE + index * block_size) for index in range(block_count)]

        reader.check(0, header_size)
        if file_size < header_size:
            raise FormatError(f"the {magic} file size is smaller than its header", code="bad-layout")

        end = header_size
        present = [block for block in blocks if not block.is_null and not block.is_empty]

        for block in sorted(present, key=lambda block: block.offset):
            if block.offset < end:
                raise FormatError(f"the {magic} file has overlapping blocks or header", code="bad-layout")
            if block.size < BLOCK_HEADER_SIZE:
                raise FormatError(f"a {magic} block is smaller than its header", code="bad-layout")

            end = block.offset + block.size
            if end > file_size:
                raise FormatError(f"a {magic} block exceeds the declared file size", code="bad-offset")

        version = Version.from_u32(raw_version, family)
        return cls(magic, platform, header_size, version, file_size, blocks)

    def find_block(self, type_id: int) -> SizedReference | None:
        for block in self.blocks:
            if block.type_id == type_id and not block.is_null:
                return block

        return None

    def require_block(self, type_id: int) -> SizedReference:
        block = self.find_block(type_id)
        if block is None:
            raise FormatError(f"the {self.magic} file has no block of type 0x{type_id:X}", code="missing-section")

        return block

    def require_version(self, versions: Mapping[Platform, VersionRange]) -> None:
        """Check the version against the ones the file's platform reads (by_platform())."""
        supported = versions.get(self.platform)
        if supported is None:
            raise UnsupportedError(f"unsupported {self.magic!r} files for platform {self.platform.value!r}")

        if self.version not in supported:
            raise UnsupportedError(
                f"unsupported {self.magic!r} version {self.version}, expected {supported}", code="unknown-version"
            )


@dataclass(frozen=True, slots=True)
class HeaderSlots:
    file_size: Slot
    blocks: list[Slot]


def write_file_header(
    writer: BinaryWriter, platform: Platform, kind: str, version: Version, block_count: int
) -> HeaderSlots:
    if platform.sdk_family is Family.NW4R:
        raise WriteError(f"platform {platform.value!r} requires an NW4R header")

    if writer.byte_order is not platform.byte_order:
        raise WriteError(f"platform {platform.value!r} requires {platform.byte_order.name.lower()}-endian output")

    header_size = FILE_HEADER_SIZE + block_count * size_of(SizedReference)
    writer.write(FileKind(kind).magic(family_of(platform)).encode("ascii"))
    writer.write(platform.byte_order.bom)
    writer.u16(align_up(header_size, HEADER_ALIGNMENT))
    writer.u32(version.to_u32())
    file_size = writer.reserve("I")
    writer.pack("H2x", block_count)

    blocks = [reserve_sized_reference(writer) for _ in range(block_count)]
    writer.align(HEADER_ALIGNMENT)

    return HeaderSlots(file_size, blocks)


def check_block(reader: BinaryReader, block: SizedReference, magic: str) -> int:
    if block.size < BLOCK_HEADER_SIZE:
        raise FormatError(
            f"the {magic} block is smaller than its header", code="bad-layout", where=f"the {magic} block"
        )

    found = reader.bytes_at(block.offset, len(magic))
    if found != magic.encode("ascii"):
        raise FormatError(
            f"expected a {magic} block, got {found!r}",
            offset=block.offset,
            code="bad-magic",
            where=f"the {magic} block",
        )

    if reader.u32_at(block.offset + 4) != block.size:
        raise FormatError(
            f"the {magic} block size does not match its reference", code="bad-layout", where=f"the {magic} block"
        )

    return block.offset + BLOCK_HEADER_SIZE


def block_body(reader: BinaryReader, block: SizedReference, magic: str, *, unstored: int = 0) -> BinaryReader:
    start = check_block(reader, block, magic)
    size = block.size - BLOCK_HEADER_SIZE
    available = reader.size - start
    if size > available + unstored:
        reader.check(start, size)

    return BinaryReader(reader.view_at(start, min(size, available)), reader.byte_order)


def check_block_types(header: FileHeader, types: Collection[int]) -> list[SizedReference]:
    blocks = header.blocks[: len(header.blocks) - empty_block_entries(header)]
    found = [block.type_id for block in blocks]
    if found != [type_id for type_id in types if type_id in found]:
        listed = ", ".join(f"0x{type_id:04X}" for type_id in found)
        raise UnsupportedError(f"unsupported block sequence {listed} for {header.magic!r}", code="bad-layout")

    return blocks


def empty_block_entries(header: FileHeader) -> int:
    count = 0
    for block in reversed(header.blocks):
        if not block.is_empty:
            break

        count += 1

    return count


def fill_empty_block_entries(writer: BinaryWriter, header: HeaderSlots, used: int) -> None:
    for slot in header.blocks[used:]:
        writer.fill(slot, NULL_TYPE, 0, 0)


def aligned_starts(sizes: Iterable[int], first: int, alignment: int) -> list[int]:
    starts = []
    position = first
    for size in sizes:
        starts.append(position - BLOCK_HEADER_SIZE)
        position = align_up(position + size, alignment)

    return starts


def check_padding(reader: BinaryReader, start: int, end: int) -> None:
    if end < start:
        raise FormatError("data overlaps the data before it", offset=end, code="bad-layout")

    if any(reader.view_at(start, end - start)):
        raise UnsupportedError("padding that isn't zero is not supported", offset=start, code="bad-value")


@contextmanager
def write_block(
    writer: BinaryWriter, slots: Mapping[ElementType, Slot], type_id: ElementType, magic: str, *, padded: bool = True
) -> Iterator[None]:
    start = writer.pos
    writer.write(magic.encode("ascii"))
    size_slot = writer.reserve("I")
    yield

    if padded:
        writer.align(BLOCK_ALIGNMENT)

    size = writer.pos - start
    writer.fill(size_slot, size)
    point_sized_reference(writer, slots[type_id], type_id, 0, start, size)
