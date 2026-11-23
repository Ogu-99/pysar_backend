"""Carry field state and reference placement through binary record I/O.

Struct creates a ReadContext or WriteContext for each operation. Nested records share the context but keep their own
field values and starting offsets. WriteContext queues reference targets until their containing record is complete.
"""

import dataclasses
import enum
from collections import deque
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NamedTuple

from pysar_core.binary.kinds import Kind, format_size
from pysar_core.binary.reader import BinaryReader
from pysar_core.binary.writer import BinaryWriter
from pysar_core.errors import FormatError, PysarCoreError
from pysar_core.versions import Version

if TYPE_CHECKING:
    from pysar_core.binary.layouts import Layout


MAX_DEPTH = 64


class Placement(enum.Enum):
    """Choose depth-first or breadth-first placement of referenced records.

    Depth-first writes each target and its descendants before the next sibling. Breadth-first writes siblings first.
    """

    DEPTH_FIRST = "depth first"
    BREADTH_FIRST = "breadth first"


@dataclasses.dataclass(slots=True)
class CurrentStruct:
    """Keep field state for one active record. object_to_write is None during decoding."""

    layout: "Layout | None"
    start_offset: int
    entry_name: str | None = None

    decoded_values: dict[str, Any] = dataclasses.field(default_factory=dict)

    object_to_write: Any = None


class _Context:
    def __init__(self, base: int | None, version: Version | None) -> None:
        self.base = base

        self.version = version

        self.current = CurrentStruct(None, 0)
        self._struct_stack: list[CurrentStruct] = []

    @property
    def required_base(self) -> int:
        """Return the reference origin in bytes. Raises TypeError when no base was supplied."""
        if self.base is None:
            raise TypeError("relative references require a base byte offset")

        return self.base

    @property
    def struct_start(self) -> int:

        return self.current.start_offset

    def stores(self, field_name: str) -> bool:

        layout = self.current.layout
        return layout is None or field_name not in layout.missing_names

    def enter(self, layout: "Layout", start: int, item: Any = None) -> CurrentStruct:
        """Start a nested record. Each successful call requires a matching leave().

        Args:
            start: Absolute byte offset of the record.
            item: Record being written. None during reading.
        """
        self._struct_stack.append(self.current)
        self.current = CurrentStruct(layout, start, object_to_write=item)
        return self.current

    def leave(self) -> None:

        self.current = self._struct_stack.pop()


class ReadContext(_Context):
    """Decode nested records while rejecting reference cycles and excessive nesting.

    Attributes:
        skipped: Collects the errors of entries that tolerant table kinds skip. None reads strictly.
    """

    def __init__(
        self,
        reader: BinaryReader,
        base: (int | None),
        version: (Version | None) = None,
        *,
        skipped: list[PysarCoreError] | None = None,
    ) -> None:
        super().__init__(base, version)
        self.reader = reader
        self.skipped = skipped
        self._active_reads: set[tuple[Kind, int]] = set()

    def read(self, kind: Kind, offset: int) -> Any:

        return self.read_with_end(kind, offset)[0]

    def read_with_end(self, kind: Kind, offset: int) -> tuple[Any, int]:
        """Return the decoded value and the first byte after its inline data. References may point beyond that byte."""
        key = self._begin_read(kind, offset)
        try:
            fmt = kind.format
            if fmt is None:
                return kind.read(self, offset)

            values = self.reader.unpack_at(offset, fmt)
            end_offset = offset + format_size(fmt)
            return kind.decode(self, values, offset), end_offset
        finally:
            self._active_reads.remove(key)

    def decode(self, kind: Kind, values: tuple[Any, ...], offset: int) -> Any:
        key = self._begin_read(kind, offset)
        try:
            return kind.decode(self, values, offset)
        finally:
            self._active_reads.remove(key)

    def _begin_read(self, kind: Kind, offset: int) -> tuple[Kind, int]:
        key = (kind, offset)
        if key in self._active_reads:
            raise FormatError(
                f"cyclic reference to {type(kind).__name__} at byte {offset}", offset=offset, code="bad-offset"
            )

        if len(self._active_reads) >= MAX_DEPTH:
            raise FormatError(f"reference nesting exceeds {MAX_DEPTH} levels", offset=offset, code="bad-offset")

        self._active_reads.add(key)
        return key

    def field(self, name: str) -> Any:

        values = self.current.decoded_values
        if name not in values:
            raise TypeError(f"field {name!r} has not been decoded")

        return values[name]

    def list_length(self) -> int:
        """Read the count associated with the current list field."""
        current = self.current
        if current.layout is None or current.entry_name not in current.layout.counts:
            raise TypeError(f"list field {current.entry_name!r} has no count")

        count_name, count = current.layout.counts[current.entry_name]
        return count.length(self, count_name)


class _ReferenceTarget(NamedTuple):
    rank: int
    kind: Kind
    value: Any

    fill_reference: Callable[[int], None]

    alignment: int
    path: tuple[str | int, ...]


class WriteContext(_Context):
    """Place referenced data after its containing record and retain the active field path for errors."""

    def __init__(
        self,
        writer: BinaryWriter,
        base: (int | None),
        placement: Placement = Placement.DEPTH_FIRST,
        version: (Version | None) = None,
    ) -> None:
        super().__init__(base, version)
        self.writer = writer
        self.placement = placement
        self.steps: list[str | int] = []
        self._target_stack: list[list[_ReferenceTarget]] = []

        self._target_queue: deque[_ReferenceTarget] = deque()
        self._draining_queue = False

    def field(self, name: str) -> Any:

        return getattr(self.current.object_to_write, name)

    def write(self, kind: Kind, value: Any) -> None:
        self._target_stack.append([])
        self.write_inline(kind, value)
        targets = self._target_stack.pop()

        targets.sort(key=lambda target: target.rank)

        if self.placement is Placement.DEPTH_FIRST:
            for target in targets:
                self._place(target)
        else:
            self._target_queue.extend(targets)

            if not self._target_stack and not self._draining_queue:
                self._drain_target_queue()

    def write_inline(self, kind: Kind, value: Any) -> None:
        """Write inline fields. Referenced data stays queued until its enclosing write completes."""
        fmt = kind.format
        if fmt is None:
            kind.write(self, value)
            return

        values = kind.encode(self, value, self.writer.pos)
        self.writer.pack(fmt, *values)

    def write_later(self, kind: Kind, value: Any, fill_reference: Callable[[int], None], alignment: int = 1) -> None:
        """Queue a target and its reference patch. The callback receives the target's absolute byte offset."""
        alignment = max(alignment, kind.alignment_for(self.version))
        current = self.current
        rank = 0
        if current.layout is not None and current.entry_name is not None:
            rank = current.layout.rank(current.entry_name)

        target = _ReferenceTarget(rank, kind, value, fill_reference, alignment, tuple(self.steps))
        self._target_stack[-1].append(target)

    def _place(self, target: _ReferenceTarget) -> None:
        parent_steps = self.steps
        self.steps = list(target.path)
        self.writer.align(target.alignment)
        target.fill_reference(self.writer.pos)
        self.write(target.kind, target.value)
        self.steps = parent_steps

    def _drain_target_queue(self) -> None:
        self._draining_queue = True
        try:
            while self._target_queue:
                self._place(self._target_queue.popleft())
        finally:
            self._draining_queue = False
