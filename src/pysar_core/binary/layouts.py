"""Compile record declarations into aligned binary layouts.

Layout groups fixed-size fields for bulk packing and keeps variable-size fields as separate operations.
Struct caches these layouts per file version. decode() and encode() are only used when a layout has a fixed format.
"""

import dataclasses
from typing import TYPE_CHECKING, Any, NamedTuple, cast

from pysar_core.binary.contexts import CurrentStruct, ReadContext, WriteContext
from pysar_core.binary.kinds import Count, Kind, add_to_path, format_size
from pysar_core.errors import PysarCoreError
from pysar_core.versions import Feature, Version

if TYPE_CHECKING:
    from pysar_core.binary.structs import Struct


@dataclasses.dataclass(frozen=True, slots=True)
class LayoutEntry:
    name: str
    kind: Kind


class MissingField(NamedTuple):
    """Record a field omitted by the selected file version."""

    name: str

    feature: Feature
    version: Version


@dataclasses.dataclass(frozen=True, slots=True)
class _FixedLayoutEntry:
    name: str
    kind: Kind

    byte_offset: int  # Relative to this group rather than the containing record.

    value_slice: slice


class _FixedEntryGroup:
    """Pack consecutive fixed-size fields together and retain each field's byte and value offsets."""

    def __init__(self, entries: list[LayoutEntry], *, packed: bool) -> None:
        alignments = [1 if packed else entry.kind.alignment for entry in entries]
        self.alignment = max(alignments, default=1)
        self.entries: list[_FixedLayoutEntry] = []

        formats = []
        byte_offset = value_count = 0
        for entry, alignment in zip(entries, alignments, strict=True):
            gap = -byte_offset % alignment
            if gap:
                formats.append(f"{gap}x")
                byte_offset += gap

            entry_format = entry.kind.format or ""

            value_slice = slice(value_count, value_count + entry.kind.value_count)
            self.entries.append(_FixedLayoutEntry(entry.name, entry.kind, byte_offset, value_slice))

            formats.append(entry_format)
            byte_offset += format_size(entry_format)
            value_count += entry.kind.value_count

        self.format = "".join(formats)
        self.size = byte_offset
        self.value_count = value_count

    def decode(self, context: ReadContext, unpacked_values: tuple[Any, ...], group_offset: int) -> None:
        current = context.current
        for entry in self.entries:
            current.entry_name = entry.name
            try:
                entry_offset = group_offset + entry.byte_offset
                entry_values = unpacked_values[entry.value_slice]
                value = entry.kind.decode(context, entry_values, entry_offset)
            except PysarCoreError as error:
                add_to_path(error, entry.name)
                raise

            current.decoded_values[entry.name] = value

    def encode(self, context: WriteContext, item: Any, group_offset: int) -> list[Any]:
        current = context.current
        values: list[Any] = []
        for entry in self.entries:
            current.entry_name = entry.name
            context.steps.append(entry.name)
            value = getattr(item, entry.name) if entry.kind.is_field else None
            entry_offset = group_offset + entry.byte_offset
            values.extend(entry.kind.encode(context, value, entry_offset))
            context.steps.pop()

        return values


def _group_fixed_entries(entries: list[LayoutEntry], *, packed: bool) -> list[_FixedEntryGroup | LayoutEntry]:

    parts: list[_FixedEntryGroup | LayoutEntry] = []
    pending_entries: list[LayoutEntry] = []
    for entry in entries:
        if entry.kind.format is not None:
            if parts and pending_entries and not packed and entry.kind.alignment > pending_entries[0].kind.alignment:
                parts.append(_FixedEntryGroup(pending_entries, packed=packed))
                pending_entries = []

            pending_entries.append(entry)
            continue

        if pending_entries:
            parts.append(_FixedEntryGroup(pending_entries, packed=packed))
            pending_entries = []

        parts.append(entry)

    if pending_entries or not parts:
        parts.append(_FixedEntryGroup(pending_entries, packed=packed))

    return parts


def _counts(entries: list[LayoutEntry]) -> dict[str, tuple[str, Count]]:
    counts: dict[str, tuple[str, Count]] = {}
    for entry in entries:
        if isinstance(entry.kind, Count):
            for name in entry.kind.fields:
                counts[name] = (entry.name, entry.kind)

    return counts


class Layout:
    """Compile the fields stored by one record version. Omitted fields keep their dataclass defaults."""

    def __init__(
        self,
        cls: "type[Struct]",
        entries: list[LayoutEntry],
        size: int | None,
        place_first: tuple[str, ...] = (),
        *,
        packed: bool = False,
        missing: tuple[MissingField, ...] = (),
        version: Version | None = None,
    ) -> None:
        self.cls = cls
        self.version = version

        self.missing = missing
        self.missing_names = frozenset(field.name for field in missing)

        self.packed = packed
        self.alignment = 1

        if not packed:
            self.alignment = max((entry.kind.alignment_for(version) for entry in entries), default=1)

        self._ranks = self._ranks_of(place_first, entries)

        self.counts = _counts(entries)
        self.parts = _group_fixed_entries(entries, packed=packed)
        self.positions = self._fixed_positions()

        self.fixed_group: _FixedEntryGroup | None = None
        self.format: str | None = None
        self.size: int | None = None
        self.value_count = 0

        if len(self.parts) == 1 and isinstance(self.parts[0], _FixedEntryGroup):
            self._compile_fixed(self.parts[0], size)
        elif size is not None:
            raise TypeError(f"struct {cls.__name__!r} has variable size and cannot declare size={size!r}")

    def _ranks_of(self, place_first: tuple[str, ...], entries: list[LayoutEntry]) -> dict[str, int]:
        placed = [name for name in place_first if name not in self.missing_names]
        names = {entry.name for entry in entries}
        unknown = [name for name in placed if name not in names]
        if unknown:
            raise TypeError(f"struct {self.cls.__name__!r} has no field {unknown[0]!r} to place first")

        return {name: rank for rank, name in enumerate(placed)}

    def _fixed_positions(self) -> dict[str, int]:

        positions: dict[str, int] = {}
        end = 0
        for part in self.parts:
            if isinstance(part, LayoutEntry):
                positions[part.name] = end + -end % self._alignment(part)
                break

            positions.update((entry.name, entry.byte_offset) for entry in part.entries)
            end = part.size

        return positions

    def _compile_fixed(self, group: _FixedEntryGroup, declared: int | None) -> None:

        self.fixed_group = group
        self.size = group.size + -group.size % self.alignment

        if declared is not None and declared != self.size:
            raise TypeError(f"struct {self.cls.__name__!r} occupies {self.size} bytes, declared size is {declared}")

        # Version-dependent records still use read()/write() when this version has a fixed layout.
        group.format += f"{self.size - group.size}x"
        group.size = self.size
        self.format = group.format
        self.value_count = group.value_count

    def rank(self, name: str) -> int:
        return self._ranks.get(name, len(self._ranks))

    def decode(self, context: ReadContext, values: tuple[Any, ...], offset: int) -> Any:
        group = cast(_FixedEntryGroup, self.fixed_group)
        current = context.enter(self, offset)
        try:
            group.decode(context, values, offset)
            return self._create(current)
        finally:
            context.leave()

    def encode(self, context: WriteContext, item: Any, offset: int) -> tuple[Any, ...]:
        group = cast(_FixedEntryGroup, self.fixed_group)
        context.enter(self, offset, item)
        try:
            return tuple(group.encode(context, item, offset))
        finally:
            context.leave()

    def read(self, context: ReadContext, offset: int) -> tuple[Any, int]:
        current = context.enter(self, offset)
        try:
            position = offset
            for part in self.parts:
                position += -(position - offset) % self._alignment(part)
                if isinstance(part, _FixedEntryGroup):
                    values = context.reader.unpack_at(position, part.format)
                    part.decode(context, values, position)
                    position += part.size
                    continue

                current.entry_name = part.name
                try:
                    value, position = part.kind.read(context, position)
                except PysarCoreError as error:
                    add_to_path(error, part.name)
                    raise

                current.decoded_values[part.name] = value

            return self._create(current), position
        finally:
            context.leave()

    def write(self, context: WriteContext, item: Any) -> None:
        writer = context.writer
        start = writer.pos
        current = context.enter(self, start, item)
        try:
            for part in self.parts:
                writer.align(self._alignment(part), start)
                if isinstance(part, _FixedEntryGroup):
                    writer.pack(part.format, *part.encode(context, item, writer.pos))
                else:
                    current.entry_name = part.name
                    context.steps.append(part.name)
                    part.kind.write(context, getattr(item, part.name))
                    context.steps.pop()
        finally:
            context.leave()

    def _create(self, current: CurrentStruct) -> Any:

        fields = self.cls.__dataclass_fields__
        stored = {name: value for name, value in current.decoded_values.items() if name in fields}
        return self.cls(**stored)

    def _alignment(self, part: _FixedEntryGroup | LayoutEntry) -> int:
        if self.packed:
            return 1

        if isinstance(part, _FixedEntryGroup):
            return part.alignment

        return part.kind.alignment_for(self.version)
