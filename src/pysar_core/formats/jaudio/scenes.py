"""Read and write JAudio sound-category and effect scenes.

read_sound_scenes() loads category limits. read_fx_scenes() loads effect-line settings and buffer sizes.
The matching writers preserve these scene-indexed tables.
"""

from dataclasses import dataclass, field
from typing import Annotated

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, align_up
from pysar_core.binary.structs import Struct, s16, s32, size_of, u8, u16
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats.jaudio.common import ALIGNMENT, OFFSET_SIZE
from pysar_core.platform import ByteOrder

FX_LINE_COUNT = 4
FILTER_COEFFICIENT_COUNT = 8


class SceneCategory(Struct, size=0x02):
    track_count: u8 = 0
    object_max: u8 = 0


class FxLine(Struct, size=0x20):
    enabled: u8 = 0
    send_idx0: u16 = 0
    volume0: s16 = 0
    send_idx1: u16 = 0
    volume1: s16 = 0
    circular_buffer_size: s32 = 0
    filter_coeffs: Annotated[tuple[s16, ...], FILTER_COEFFICIENT_COUNT] = (0,) * FILTER_COEFFICIENT_COUNT


CATEGORY_SIZE = size_of(SceneCategory)
FX_LINE_SIZE = size_of(FxLine)
FX_SCENE_SIZE = FX_LINE_COUNT * FX_LINE_SIZE


@dataclass(slots=True)
class SoundScenes:
    scenes: list[list[SceneCategory]] = field(default_factory=list)


@dataclass(slots=True)
class FxScenes:
    buffer_sizes: tuple[int, ...] = (0,) * FX_LINE_COUNT
    unknown: tuple[int, ...] = ()
    scenes: list[list[FxLine]] = field(default_factory=list)


def read_sound_scenes(data: Buffer, category_count: int) -> SoundScenes:
    reader = BinaryReader(data, ByteOrder.BIG)
    offsets = _read_offsets(reader, 0)
    scene_size = category_count * CATEGORY_SIZE
    start = OFFSET_SIZE * (1 + len(offsets))
    table = SoundScenes()
    for index, offset in enumerate(offsets):
        _check_offset(offset, start + index * scene_size, "sound")
        table.scenes.append(
            [SceneCategory.read(reader, offset + category * CATEGORY_SIZE) for category in range(category_count)]
        )

    _check_end(reader, start + len(offsets) * scene_size, "Sound")
    return table


def read_fx_scenes(data: Buffer) -> FxScenes:
    reader = BinaryReader(data, ByteOrder.BIG)
    count = reader.u32_at(0)
    buffer_sizes = reader.unpack_at(OFFSET_SIZE, f"{FX_LINE_COUNT}I")
    offsets_start = OFFSET_SIZE * (1 + FX_LINE_COUNT)
    offsets = [offset for (offset,) in reader.unpack_records_at(offsets_start, "I", count)]

    words_start = offsets_start + count * OFFSET_SIZE
    start = offsets[0] if offsets else words_start
    if start < words_start or (start - words_start) % OFFSET_SIZE:
        raise FormatError("the first effect scene starts inside the table", code="bad-layout")

    word_count = (start - words_start) // OFFSET_SIZE
    unknown = reader.unpack_at(words_start, f"{word_count}I")
    table = FxScenes(buffer_sizes, unknown)
    for index, offset in enumerate(offsets):
        _check_offset(offset, start + index * FX_SCENE_SIZE, "effect")
        table.scenes.append([FxLine.read(reader, offset + line * FX_LINE_SIZE) for line in range(FX_LINE_COUNT)])

    _check_end(reader, start + count * FX_SCENE_SIZE, "Effect")
    if write_fx_scenes(table) != bytes(data):
        raise UnsupportedError("effect scenes with data between their settings aren't supported")

    return table


def _read_offsets(reader: BinaryReader, position: int) -> list[int]:
    count = reader.u32_at(position)
    records = reader.unpack_records_at(position + OFFSET_SIZE, "I", count)
    return [offset for (offset,) in records]


def _check_offset(offset: int, expected: int, what: str) -> None:
    if offset != expected:
        raise UnsupportedError(
            f"tables of {what} scenes that aren't in order aren't supported", offset=offset, code="bad-layout"
        )


def _check_end(reader: BinaryReader, end: int, what: str) -> None:
    reader.check(0, end)
    padding = reader.view_at(end, reader.size - end)
    if reader.size != align_up(end, ALIGNMENT) or any(padding):
        raise UnsupportedError(f"unsupported data after {what} scenes", offset=end, code="bad-layout")


def write_sound_scenes(table: SoundScenes) -> bytes:
    sizes = {len(scene) for scene in table.scenes}
    if len(sizes) > 1:
        raise WriteError("the sound scenes have settings for different categories")

    scene_size = sizes.pop() * CATEGORY_SIZE if sizes else 0
    writer = BinaryWriter(ByteOrder.BIG)
    count = len(table.scenes)
    start = OFFSET_SIZE * (1 + count)
    writer.u32(count)
    for index in range(count):
        writer.u32(start + index * scene_size)

    for scene in table.scenes:
        for category in scene:
            category.write(writer)

    writer.align(ALIGNMENT)
    return writer.getvalue()


def write_fx_scenes(table: FxScenes) -> bytes:
    if len(table.buffer_sizes) != FX_LINE_COUNT:
        raise WriteError(f"the DSP has {FX_LINE_COUNT} effect lines")

    if any(len(scene) != FX_LINE_COUNT for scene in table.scenes):
        raise WriteError(f"an effect scene sets up {FX_LINE_COUNT} lines")

    writer = BinaryWriter(ByteOrder.BIG)
    count = len(table.scenes)
    writer.u32(count)
    writer.pack(f"{FX_LINE_COUNT}I", *table.buffer_sizes)
    start = OFFSET_SIZE * (1 + FX_LINE_COUNT + count + len(table.unknown))
    for index in range(count):
        writer.u32(start + index * FX_SCENE_SIZE)

    writer.pack(f"{len(table.unknown)}I", *table.unknown)
    for scene in table.scenes:
        for line in scene:
            line.write(writer)

    writer.align(ALIGNMENT)
    return writer.getvalue()
