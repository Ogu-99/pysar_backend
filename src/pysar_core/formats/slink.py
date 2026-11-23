"""Read Nintendo SoundLink resource tables.

read() exposes the supported user and call tables with their parameters. The game_audio package interprets those
records for playback. Unsupported resource versions are rejected before table traversal.
"""

import math
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Annotated, TypeAlias

from pysar_core.binary import BinaryReader, Buffer, align_up
from pysar_core.binary.structs import Number, Struct, size_of, u32
from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.platform import ByteOrder

CONTAINER_NAMES = ("switch", "random", "random2", "blend", "sequence", "grid", "jump")
Scalar: TypeAlias = str | int | float | bool
_u64: TypeAlias = Annotated[int, Number("Q")]


class _Header(Struct):
    magic: Annotated[bytes, Number("4s")] = b"XLNK"
    file_size: u32 = 0
    version: u32 = 33
    resource_parameter_count: u32 = 0
    asset_parameter_count: u32 = 0
    trigger_parameter_count: u32 = 0
    trigger_parameters_offset: _u64 = 0
    local_properties_offset: _u64 = 0
    local_property_count: u32 = 0
    local_property_enum_count: u32 = 0
    direct_value_count: u32 = 0
    random_range_count: u32 = 0
    curve_count: u32 = 0
    curve_point_count: u32 = 0
    user_data_offset: _u64 = 0
    user_count: u32 = 0
    reserved: u32 = 0
    conditions_offset: _u64 = 0
    names_offset: _u64 = 0


@dataclass(frozen=True, slots=True)
class Reference:
    kind: int
    index: int


@dataclass(frozen=True, slots=True)
class RandomRange:
    minimum: float
    maximum: float


@dataclass(frozen=True, slots=True)
class Curve:
    property_name: str
    global_property: bool
    kind: int
    points: tuple[tuple[float, float], ...]


@dataclass(frozen=True, slots=True)
class Parameter:
    reference_type: int
    value: Scalar | Reference | RandomRange | Curve


@dataclass(frozen=True, slots=True)
class Definition:
    name: str
    kind: int
    default: Scalar


@dataclass(frozen=True, slots=True)
class Condition:
    kind: int
    weight: float | None = None
    property_type: int | None = None
    comparison: int | None = None
    value: Scalar | None = None
    enum_name: str | None = None
    raw: bytes = b""


@dataclass(frozen=True, slots=True)
class Container:
    kind: int
    children: tuple[int, ...]
    blend_all: bool
    property_name: str | None = None
    global_property: bool = False
    action_trigger: bool = False
    raw: bytes = b""

    @property
    def name(self) -> str:
        return CONTAINER_NAMES[self.kind]


@dataclass(frozen=True, slots=True)
class Call:
    key: str
    asset_index: int
    parent: int
    guid: int
    duration: int
    parameters: dict[str, Parameter]
    container: Container | None
    condition: Condition | None

    @property
    def asset_name(self) -> str | None:
        parameter = self.parameters.get("AssetName")
        return parameter.value if parameter and isinstance(parameter.value, str) else None


@dataclass(frozen=True, slots=True)
class Trigger:
    """What starts a call: a game action, a watched property or nothing ("always").

    source is the action name for "action" triggers and the property name for "property" triggers. slot names the
    action slot. A property trigger's condition is the one its call carries.
    """

    kind: str
    call: int
    source: str | None = None
    slot: str | None = None
    global_property: bool = False


@dataclass(frozen=True, slots=True)
class User:
    """A sound user, usually one game actor, with its calls and the triggers that start them.

    name is empty for a user read by hash whose name is unknown.
    """

    name: str
    name_hash: int
    calls: tuple[Call, ...]
    parameters: dict[str, Parameter]
    local_properties: tuple[str, ...]
    triggers: tuple[Trigger, ...] = ()

    def find(self, key: str) -> Call | None:
        found = [call for call in self.calls if call.key == key and call.parent == -1]
        if len(found) > 1:
            raise FormatError(f"slink user {self.name!r} has duplicate root key {key!r}", code="bad-value")
        return found[0] if found else None


@dataclass(slots=True)
class Slink:
    version: int
    user_hashes: tuple[int, ...]
    asset_definitions: tuple[Definition, ...]
    _reader: "_Reader" = field(repr=False)

    def user(self, name: str) -> User | None:
        return self._reader.user(name)

    def user_by_hash(self, name_hash: int, name: str = "") -> User | None:
        """Read a user by the CRC32 of its name. The database stores only hashes, so name may be unknown."""
        return self._reader.user_at(name_hash, name)

    def clear_cache(self, pause: Callable[[], None] | None = None, *, slice_size: int = 2000) -> None:
        """Drop the parameter records read so far, slice_size at a time with pause() between slices."""
        cache = self._reader.asset_parameters
        while cache:
            for _ in range(min(slice_size, len(cache))):
                cache.popitem()
            if pause is not None:
                pause()


def read(data: Buffer) -> Slink:
    reader = _Reader(data)
    return Slink(reader.version, tuple(reader.user_offsets), reader.asset_definitions, reader)


class _Reader:
    def __init__(self, data: Buffer) -> None:
        self.reader = BinaryReader(data, ByteOrder.LITTLE)
        reader = self.reader
        header = _Header.read(reader, 0)
        if header.magic != b"XLNK":
            raise FormatError(
                f"xlnk magic must be b'XLNK', got {header.magic!r}", code="bad-magic", where="the file header"
            )

        if header.file_size != reader.size:
            raise FormatError(
                f"xlnk declared size is {header.file_size}, supplied data has {reader.size} bytes",
                code="truncated" if header.file_size > reader.size else "bad-layout",
                where="the file header",
            )

        self.version = header.version
        if self.version not in (33, 34):
            raise UnsupportedError(
                f"xlnk version {self.version} is not supported", code="unknown-version", where="the file header"
            )

        definitions_start = self.read_user_table(header.user_count)
        size, user_count, asset_count, _, trigger_count = reader.unpack_at(definitions_start, "5I")

        self.asset_parameters_start = definitions_start + align_up(size, 8)
        self.trigger_parameters_start = header.trigger_parameters_offset
        local = header.local_properties_offset
        self.user_data_start = header.user_data_offset
        self.conditions_start = header.conditions_offset
        self.names_start = header.names_offset

        regions = [
            definitions_start,
            self.asset_parameters_start,
            self.trigger_parameters_start,
            local,
            self.user_data_start,
            self.conditions_start,
            self.names_start,
            reader.size,
        ]

        if regions != sorted(regions) or definitions_start + size > self.asset_parameters_start:
            raise FormatError("the XLNK tables overlap or are out of order", code="bad-layout")

        self.read_definitions(definitions_start, size, user_count, asset_count, trigger_count)
        if asset_count > 64:
            raise UnsupportedError(
                f"xlnk asset parameter count {asset_count} exceeds its 64-bit mask", code="bad-count"
            )

        self.locate_value_tables(header)
        self.locate_user_ranges()
        self.asset_parameters: dict[int, dict[str, Parameter]] = {}

    def locate_value_tables(self, header: _Header) -> None:
        local = header.local_properties_offset
        self.direct_count = header.direct_value_count
        self.random_count = header.random_range_count
        self.curve_count = header.curve_count
        self.curve_point_count = header.curve_point_count
        self.direct_values_start = local + 8 * (header.local_property_count + header.local_property_enum_count)
        self.random_ranges_start = self.direct_values_start + self.direct_count * 4
        self.curves_start = self.random_ranges_start + self.random_count * 8
        self.curve_points_start = self.curves_start + self.curve_count * 24
        self.check_range(local, self.curve_points_start + self.curve_point_count * 8 - local, self.user_data_start)

    def locate_user_ranges(self) -> None:
        positions = sorted(self.user_offsets.values())
        if len(set(positions)) != len(positions):
            raise FormatError("the XLNK user records share a data offset", code="bad-layout")

        for start in positions:
            if start < self.user_data_start or start >= self.conditions_start:
                raise FormatError(
                    f"xlnk user at 0x{start:X} is outside 0x{self.user_data_start:X}..0x{self.conditions_start:X}",
                    code="bad-offset",
                )

        self.user_ends = dict(pairwise([*positions, self.conditions_start]))

    def read_user_table(self, count: int) -> int:
        start = size_of(_Header)
        self.reader.check(start, count * 4)
        offsets = align_up(start + count * 4, 8)
        self.reader.check(offsets, count * 8)
        hashes = tuple(self.reader.u32_at(start + i * 4) for i in range(count))
        if tuple(sorted(set(hashes))) != hashes:
            raise FormatError("the XLNK user hashes must be unique and sorted", code="bad-value")

        self.user_offsets = {key: self.u64_at(offsets + i * 8) for i, key in enumerate(hashes)}
        return offsets + count * 8

    def read_definitions(self, start: int, size: int, user_count: int, asset_count: int, trigger_count: int) -> None:
        count = user_count + asset_count + trigger_count
        strings = start + 24 + 24 * count
        self.check_range(start + 24, count * 24, start + size)
        definitions = tuple(self.read_definition(start + 24 + 24 * i, strings, start + size) for i in range(count))
        self.user_definitions = definitions[:user_count]
        self.asset_definitions = definitions[user_count : user_count + asset_count]
        groups = (("user", self.user_definitions), ("asset", self.asset_definitions))

        for group, members in groups:
            names = [definition.name for definition in members]
            if len(set(names)) != len(names):
                raise FormatError(f"the XLNK {group} parameter definitions contain duplicate names", code="bad-value")

    def u64_at(self, offset: int) -> int:
        value: int = self.reader.unpack_at(offset, "Q")[0]
        return value

    def check_range(self, offset: int, size: int, end: int) -> None:
        self.reader.check(offset, size)
        if offset + size > end:
            raise FormatError(
                f"xlnk record ends at 0x{offset + size:X}, past its table boundary 0x{end:X}",
                offset=offset,
                code="bad-layout",
            )

    def read_string(self, offset: int, base: int | None = None, end: int | None = None) -> str:
        start = (self.names_start if base is None else base) + offset
        limit = self.reader.size if end is None else end
        self.check_range(start, 1, limit)
        with self.reader.view_at(0, limit) as data:
            reader = BinaryReader(data, ByteOrder.LITTLE)
            return reader.cstring_at(start, "utf-8")

    def read_definition(self, offset: int, strings: int, end: int) -> Definition:
        name, kind, value = self.reader.unpack_at(offset, "QI4xQ")
        if kind == 4:
            default: Scalar = self.read_string(value, strings, end)
        elif kind == 1:
            default = self.reader.unpack_at(offset + 16, "d")[0]
        elif kind == 0:
            default = self.reader.unpack_at(offset + 16, "q")[0]
        elif kind in (2, 3, 5):
            default = bool(value) if kind == 2 else value
        else:
            raise UnsupportedError(f"xlnk parameter type {kind} is not supported")
        return Definition(self.read_string(name, strings, end), kind, default)

    def read_parameter(self, raw: int, definition: Definition) -> Parameter:
        kind, index = raw >> 24, raw & 0xFFFFFF
        value: Scalar | Reference | RandomRange | Curve
        if kind == 0:
            if index >= self.direct_count:
                raise FormatError(
                    f"xlnk direct-value index {index} exceeds its table of {self.direct_count} entries",
                    code="bad-reference",
                )

            offset = self.direct_values_start + index * 4
            if definition.kind == 1:
                value = self.reader.unpack_at(offset, "f")[0]
            elif definition.kind == 0:
                value = self.reader.unpack_at(offset, "i")[0]
            else:
                value = self.reader.u32_at(offset)
                if definition.kind == 2:
                    value = bool(value)

        elif kind == 1:
            value = self.read_string(index)
        elif kind == 2:
            value = self.read_curve(index)
        elif kind == 3 or 6 <= kind < 18:
            if index >= self.random_count:
                raise FormatError(
                    f"xlnk random-range index {index} exceeds its table of {self.random_count} entries",
                    code="bad-reference",
                )

            low, high = self.reader.unpack_at(self.random_ranges_start + index * 8, "ff")

            value = RandomRange(low, high)
        elif kind == 5:
            value = index
        else:
            value = Reference(kind, index)

        return Parameter(kind, value)

    def read_curve(self, index: int) -> Curve:
        if index >= self.curve_count:
            raise FormatError(
                f"xlnk curve index {index} exceeds its table of {self.curve_count} entries", code="bad-reference"
            )

        start, count, kind, is_global, name = self.reader.unpack_at(self.curves_start + index * 24, "4HQ")

        if start + count > self.curve_point_count:
            raise FormatError(
                f"xlnk curve points {start}..{start + count} exceed the table of {self.curve_point_count} points",
                code="bad-reference",
            )

        points = tuple(
            self.reader.unpack_at(self.curve_points_start + i * 8, "ff") for i in range(start, start + count)
        )

        return Curve(self.read_string(name), bool(is_global), kind, points)

    def read_asset(self, offset: int) -> dict[str, Parameter]:
        if offset in self.asset_parameters:
            return self.asset_parameters[offset]
        start = self.asset_parameters_start + offset

        self.check_range(start, 8, self.trigger_parameters_start)
        mask = self.u64_at(start)

        if mask >> len(self.asset_definitions):
            raise FormatError(f"xlnk asset mask 0x{mask:X} refers to an undefined parameter", code="bad-reference")

        self.check_range(start + 8, mask.bit_count() * 4, self.trigger_parameters_start)
        parameters = {definition.name: Parameter(-1, definition.default) for definition in self.asset_definitions}

        cursor = start + 8
        for i, definition in enumerate(self.asset_definitions):
            if mask & (1 << i):
                parameters[definition.name] = self.read_parameter(self.reader.u32_at(cursor), definition)
                cursor += 4

        self.asset_parameters[offset] = parameters
        return parameters

    def read_condition(self, offset: int) -> Condition | None:
        if offset in (0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF):
            return None

        start = self.conditions_start + offset
        self.check_range(start, 4, self.names_start)
        kind = self.reader.u32_at(start)
        if kind in (1, 2):
            self.check_range(start, 8, self.names_start)
            weight = self.reader.unpack_at(start + 4, "f")[0]
            if not math.isfinite(weight) or weight < 0:
                raise FormatError(
                    f"xlnk random weight must be finite and nonnegative, got {weight!r}", code="bad-value"
                )

            return Condition(kind, weight=weight)

        if kind == 0:
            self.check_range(start, 16, self.names_start)
            property_type, comparison, _, _ = self.reader.unpack_at(start + 4, "4B")
            size = 24 if property_type == 0 else 16
            self.check_range(start, size, self.names_start)
            value: Scalar = (
                self.reader.unpack_at(start + 12, "f")[0]
                if property_type in (2, 5)
                else self.reader.unpack_at(start + 12, "i")[0]
            )

            if property_type == 3:
                value = bool(value)

            name = self.read_string(self.u64_at(start + 16)) if property_type == 0 else None

            return Condition(
                kind,
                property_type=property_type,
                comparison=comparison,
                value=value,
                enum_name=name,
                raw=self.reader.bytes_at(start, size),
            )

        sizes = {3: 16, 4: 8, 5: 4, 6: 4}
        if kind not in sizes:
            raise UnsupportedError(f"xlnk condition type {kind} is not supported")

        self.check_range(start, sizes[kind], self.names_start)
        return Condition(kind, raw=self.reader.bytes_at(start, sizes[kind]))

    def read_container(self, start: int, end: int, calls: int) -> Container:
        self.check_range(start, 16, end)
        kind, not_all, _, _, first, last = self.reader.unpack_at(start, "4Bii")
        if kind >= len(CONTAINER_NAMES):
            raise UnsupportedError(f"xlnk container type {kind} is not supported")
        if kind == 6 and first == last == -1:
            children: tuple[int, ...] = ()
        else:
            if not 0 <= first <= last < calls:
                raise FormatError(
                    f"xlnk child call range {first}..{last} is outside 0..{calls - 1}", code="bad-reference"
                )
            children = tuple(range(first, last + 1))

        name = None
        is_global = action = False
        size = 16

        if kind == 0 or (kind == 3 and not_all):
            size = 32
            self.check_range(start, size, end)
            name = self.read_string(self.u64_at(start + 16))
            is_global, action = self.reader.unpack_at(start + 30, "2B")
        elif kind == 5:
            self.check_range(start, 40, end)
            count1, count2 = self.reader.unpack_at(start + 38, "2B")
            size = 40 + 4 * (count1 + count2 + count1 * count2)
        self.check_range(start, size, end)

        return Container(
            kind, children, not bool(not_all), name, bool(is_global), bool(action), self.reader.bytes_at(start, size)
        )

    def user(self, name: str) -> User | None:
        return self.user_at(zlib.crc32(name.encode("utf-8")), name)

    def user_at(self, key: int, name: str) -> User | None:
        if key not in self.user_offsets:
            return None

        start = self.user_offsets[key]
        end = self.user_ends[start]

        self.check_range(start, 56, end)
        local_count = self.reader.unpack_at(start + 4, "H")[0]
        count = self.reader.u32_at(start + 8)
        trigger_counts = self.reader.unpack_at(start + 20, "6I")
        cursor = start + 56

        self.check_range(cursor, local_count * 8 + len(self.user_definitions) * 4, end)
        local_properties = tuple(self.read_string(self.u64_at(cursor + i * 8)) for i in range(local_count))

        cursor += local_count * 8
        parameters = {
            definition.name: self.read_parameter(self.reader.u32_at(cursor + i * 4), definition)
            for i, definition in enumerate(self.user_definitions)
        }

        cursor += len(self.user_definitions) * 4
        calls_start = cursor + align_up(count * 2, 4)
        self.check_range(calls_start, count * 48, end)
        containers = calls_start + count * 48
        trigger_start = start + self.u64_at(start + 48)
        if not containers <= trigger_start <= end:
            raise FormatError("the XLNK user trigger table overlaps its calls or exceeds its data", code="bad-layout")

        calls = tuple(
            self.read_call(calls_start + index * 48, index, count, containers, trigger_start) for index in range(count)
        )

        _check_call_parents(calls)
        triggers = self.read_triggers(trigger_start, end, trigger_counts, count)
        return User(name, key, calls, parameters, local_properties, triggers)

    def read_triggers(self, start: int, end: int, counts: tuple[int, ...], calls: int) -> tuple[Trigger, ...]:
        # Records follow each other: action slots (16 bytes), actions (16), action triggers (40), properties (24),
        # property triggers (32) and always triggers (24). Triggers name their call by its byte offset in the
        # call table.
        slots, actions, action_triggers, properties, property_triggers, always = counts
        sizes = (16 * slots, 16 * actions, 40 * action_triggers, 24 * properties, 32 * property_triggers, 24 * always)
        self.check_range(start, sum(sizes), end)
        starts = [start]
        for size in sizes[:-1]:
            starts.append(starts[-1] + size)

        def call_at(offset: int) -> int:
            position = self.u64_at(offset)
            if position % 48 or position // 48 >= calls:
                raise FormatError(
                    f"xlnk trigger at 0x{offset:X} names call offset 0x{position:X} of {calls} calls",
                    code="bad-reference",
                )
            return position // 48

        found = []
        action_slots: dict[int, str] = {}
        for index in range(slots):
            offset = starts[0] + index * 16
            first, last = self.reader.unpack_at(offset + 8, "hh")
            for action in range(first, last + 1):
                action_slots[action] = self.read_string(self.u64_at(offset))

        sources: dict[int, tuple[str, str | None]] = {}
        for index in range(actions):
            offset = starts[1] + index * 16
            name = self.read_string(self.u64_at(offset))
            # The half-word after the first trigger holds flags
            first, _, last = self.reader.unpack_at(offset + 8, "HHi")
            for trigger in range(first, last + 1):
                sources[trigger] = (name, action_slots.get(index))
        for index in range(action_triggers):
            source: str | None = None
            slot: str | None = None
            if index in sources:
                source, slot = sources[index]
            found.append(Trigger("action", call_at(starts[2] + index * 40 + 8), source, slot))

        watched: dict[int, tuple[str, bool]] = {}
        for index in range(properties):
            offset = starts[3] + index * 24
            name = self.read_string(self.u64_at(offset))
            is_global, first, last = self.reader.unpack_at(offset + 8, "Iii")
            for trigger in range(first, last + 1):
                watched[trigger] = (name, bool(is_global))
        for index in range(property_triggers):
            watched_name, is_global = watched.get(index, ("", False))
            call = call_at(starts[4] + index * 32 + 8)
            found.append(Trigger("property", call, watched_name or None, None, is_global))

        found.extend(Trigger("always", call_at(starts[5] + index * 24 + 8)) for index in range(always))
        return tuple(found)

    def read_call(self, offset: int, index: int, count: int, containers: int, end: int) -> Call:
        (key_offset, asset_index, flags, duration, parent, guid, _, parameter_offset, condition_offset) = (
            self.reader.unpack_at(offset, "QhHiiII4xQQ")
        )

        if parent < -1 or parent >= count or parent == index:
            raise FormatError(
                f"xlnk call {index} has parent index {parent}, expected -1 or another call in 0..{count - 1}",
                offset=offset,
                code="bad-reference",
            )

        container = self.read_container(containers + parameter_offset, end, count) if flags & 1 else None

        return Call(
            self.read_string(key_offset),
            asset_index,
            parent,
            guid,
            duration,
            {} if container else self.read_asset(parameter_offset),
            container,
            self.read_condition(condition_offset),
        )


def _check_call_parents(calls: tuple[Call, ...]) -> None:
    checked: set[int] = set()
    for index in range(len(calls)):
        ancestors: set[int] = set()
        while index != -1 and index not in checked:
            if index in ancestors:
                raise FormatError("the XLNK call parents form a cycle", code="bad-reference")
            ancestors.add(index)
            index = calls[index].parent

        checked.update(ancestors)
