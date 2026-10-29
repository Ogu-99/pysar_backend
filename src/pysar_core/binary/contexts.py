import dataclasses
import enum
from collections import deque
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NamedTuple

from pysar_core.binary.kinds import Kind, format_size
from pysar_core.binary.reader import BinaryReader
from pysar_core.binary.writer import BinaryWriter
from pysar_core.errors import FormatError
from pysar_core.versions import Version

if TYPE_CHECKING:
    from pysar_core.binary.layouts import Layout

# Limit active nested reads so malformed
# references cannot exhaust the stack
MAX_DEPTH = 64


class Placement(enum.Enum):
    """The order in which referenced objects are written to the file.

    Suppose you have a "root" R, and two elements E1 and E2. And let
    E1 be a reference to REF. Then we get following write order:

        DEPTH_FIRST:   R, E1, REF, E2
        BREADTH_FIRST: R, E1, E2, REF

    """

    DEPTH_FIRST = "depth first"
    BREADTH_FIRST = "breadth first"


@dataclasses.dataclass(slots=True)
class CurrentStruct:
    """State for the struct currently being decoded or encoded"""

    layout: "Layout | None"
    start_offset: int
    entry_name: str | None = None  # The entry being read or written.

    # decoded values
    decoded_values: dict[str, Any] = dataclasses.field(default_factory=dict)

    # The object being encoded
    # If an object is read, this is None
    object_to_write: Any = None


class _Context:
    def __init__(self, base: int | None, version: Version | None) -> None:
        self.base = base  # the base offset used for this context

        self.version = version

        self.current = CurrentStruct(None, 0)
        self._struct_stack: list[CurrentStruct] = []

    @property
    def required_base(self) -> int:
        """
        Returns the base offset which this struct uses.  If the base offset is
        None, and exception is raised.
        """
        if self.base is None:
            raise TypeError("Structs that point at other data need a base to be read or written")

        return self.base

    @property
    def struct_start(self) -> int:
        """Offset of the current struct used by local references"""
        return self.current.start_offset

    def stores(self, field_name: str) -> bool:
        """Return whether a field is included in the current file version"""
        layout = self.current.layout
        return layout is None or field_name not in layout.missing_names

    def enter(self, layout: "Layout", start: int, item: Any = None) -> CurrentStruct:
        """Save the current struct's state and start processing another one.

        start: Offset of the structure
        item:  When writing: the object to be encoded
               When reading: the object to be decoded

        Every enter needs to be closed with a leave()
        """
        self._struct_stack.append(self.current)
        self.current = CurrentStruct(layout, start, object_to_write=item)
        return self.current

    def leave(self) -> None:
        """Restore the state saved by the matching enter() call"""
        self.current = self._struct_stack.pop()


#
# Reading
#


class ReadContext(_Context):
    def __init__(
            self,
            reader: BinaryReader,
            base: (int | None),
            version: (Version | None) = None
    ) -> None:
        super().__init__(base, version)
        self.reader = reader
        self._active_reads: set[tuple[Kind, int]] = set()

    def read(self, kind: Kind, offset: int) -> Any:
        """Read data at offset. Follows any reference if present."""
        return self.read_with_end(kind, offset)[0]

    def read_with_end(self, kind: Kind, offset: int) -> tuple[Any, int]:
        """Reads the data at offset and returns a tuple (value, end_offset) for the caller to know
         where the current position of the reader is"""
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
            raise FormatError("The data contains itself", offset=offset)

        if len(self._active_reads) >= MAX_DEPTH:
            raise FormatError("The data is nested too deeply", offset=offset)

        self._active_reads.add(key)
        return key

    def field(self, name: str) -> Any:
        """Look up an already-decoded entry in the current struct"""
        values = self.current.decoded_values
        if name not in values:
            raise TypeError(f"{name} is not decoded yet")

        return values[name]

    def list_length(self) -> int:
        """Returns the count of the current list being read, if any is present """
        current = self.current
        if current.layout is None or current.entry_name not in current.layout.counts:
            raise TypeError(f"Nothing counts the values of {current.entry_name}")

        count_name, count = current.layout.counts[current.entry_name]
        return count.length(self, count_name)


#
# Writing
#


class _ReferenceTarget(NamedTuple):
    rank: int     # lower rank = written earlier
    kind: Kind
    value: Any

    # A callback to fill a reference.  The argument is the target's absolute offset
    fill_reference: Callable[[int], None]

    alignment: int
    path: tuple[str | int, ...]


class WriteContext(_Context):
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
        """Reads an attribute from the object being encoded"""
        return getattr(self.current.object_to_write, name)

    def write(self, kind: Kind, value: Any) -> None:
        self._target_stack.append([])
        self.write_inline(kind, value)
        targets = self._target_stack.pop()

        # Equal ranks keep declaration order
        targets.sort(key=lambda target: target.rank)

        if self.placement is Placement.DEPTH_FIRST:
            for target in targets:
                self._place(target)
        else:
            self._target_queue.extend(targets)
            # An empty stack means all enclosing writes finished their work
            # so referenced data can follow.
            if not self._target_stack and not self._draining_queue:
                self._drain_target_queue()

    def write_inline(self, kind: Kind, value: Any) -> None:
        """Write only field data ignoring any reference data associated with it"""
        fmt = kind.format
        if fmt is None:
            kind.write(self, value)
            return

        values = kind.encode(self, value, self.writer.pos)
        self.writer.pack(fmt, *values)

    def write_later(
            self,
            kind: Kind,
            value: Any,
            fill_reference: Callable[[int], None],
            alignment: int = 1,
    ) -> None:
        """Queues any referenced data to be written at a later point during encoding"""
        alignment = max(alignment, kind.alignment_for(self.version))
        current = self.current
        rank = 0
        if current.layout is not None and current.entry_name is not None:
            rank = current.layout.rank(current.entry_name)

        target = _ReferenceTarget(
            rank, kind, value, fill_reference, alignment, tuple(self.steps)
        )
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
