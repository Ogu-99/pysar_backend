"""Declare binary records with typed fields and version-dependent layouts.

Subclass Struct and give each field a default. Numeric annotations and wrappers describe the stored representation.
from_bytes() and to_bytes() read or write a complete record with its referenced data. Layouts are cached per class and
    version.
"""

import dataclasses
import sys
from typing import Annotated, Any, ClassVar, Self, TypeVar, dataclass_transform, get_args, get_origin, get_type_hints

from pysar_core.binary.contexts import MAX_DEPTH, Placement, ReadContext, WriteContext
from pysar_core.binary.kinds import (
    Boolean,
    Count,
    CountedList,
    CString,
    FixedArray,
    ImpliedCount,
    Kind,
    Number,
    Padding,
    RangeEnd,
    Reserved,
    Wrapper,
    add_to_path,
    bool8,
    bool16,
    cstring,
    f32,
    f64,
    s8,
    s16,
    s32,
    u8,
    u16,
    u32,
)
from pysar_core.binary.layouts import Layout, LayoutEntry, MissingField
from pysar_core.binary.reader import BinaryReader, Buffer
from pysar_core.binary.writer import BinaryWriter
from pysar_core.errors import PysarCoreError, WriteError
from pysar_core.platform import ByteOrder
from pysar_core.versions import Feature, Version

__all__ = [
    "MAX_DEPTH",
    "Boolean",
    "CString",
    "Count",
    "CountedList",
    "FixedArray",
    "ImpliedCount",
    "Kind",
    "Layout",
    "Number",
    "Padding",
    "Placement",
    "RangeEnd",
    "ReadContext",
    "Reserved",
    "Struct",
    "StructKind",
    "Wrapper",
    "WriteContext",
    "add_to_path",
    "bool8",
    "bool16",
    "check_unstored",
    "converted",
    "cstring",
    "default_of",
    "f32",
    "f64",
    "kind_of",
    "layout_of",
    "offset_of",
    "s8",
    "s16",
    "s32",
    "shared_fields",
    "size_of",
    "u8",
    "u16",
    "u32",
    "unstored_error",
]


class _ClassBody(dict[str, Any]):
    """Keep repeated padding declarations even when their temporary names are reused."""

    def __init__(self) -> None:
        super().__init__()
        self.assignments: list[tuple[str, Any]] = []

    def __setitem__(self, key: str, value: Any) -> None:
        if not key.startswith("__"):
            self.assignments.append((key, value))

        super().__setitem__(key, value)


class _StructMeta(type):
    @classmethod
    def __prepare__(mcls, name: str, bases: tuple[type, ...], /, **kwargs: Any) -> _ClassBody:
        return _ClassBody()

    def __new__(mcls, name: str, bases: tuple[type, ...], namespace: dict[str, Any], **kwargs: Any) -> Any:
        size = kwargs.pop("size", None)
        place_first = tuple(kwargs.pop("place_first", ()))
        packed = bool(kwargs.pop("packed", False))

        if kwargs:
            raise TypeError(f"unknown option {next(iter(kwargs))!r} for struct {name!r}")

        cls: Any = super().__new__(mcls, name, bases, dict(namespace))

        # dataclass(slots=True) recreates the class with a plain dict. Do not compile that copy again.
        if not isinstance(namespace, _ClassBody) or not any(isinstance(base, _StructMeta) for base in bases):
            return cls

        if any(isinstance(base, _StructMeta) and base is not Struct for base in bases):
            raise TypeError(f"struct {name!r} must inherit directly from Struct")

        order = _declaration_order(cls, namespace)
        cls = dataclasses.dataclass(slots=True)(cls)
        cls._order = order
        cls._size = size
        cls._place_first = place_first
        cls._packed = packed
        cls._layouts = {}
        cls._features = None
        return cls


def _declaration_order(cls: type, namespace: _ClassBody) -> list[LayoutEntry | str]:
    name = cls.__name__
    annotations = _annotations(cls, namespace)
    order: list[LayoutEntry | str] = []
    seen: set[str] = set()
    for key, value in namespace.assignments:
        if key in annotations:
            if _is_class_var(annotations[key]):
                continue

            if key in seen:
                raise TypeError(f"field {name + '.' + key!r} is assigned twice")

            order.append(key)
            seen.add(key)
        elif isinstance(value, Kind) and not value.is_field:
            order.append(LayoutEntry(key, value))
            if vars(cls).get(key) is value:
                delattr(cls, key)

    missing = [key for key, annotation in annotations.items() if key not in seen and not _is_class_var(annotation)]
    if missing:
        raise TypeError(f"struct {name!r} requires field defaults, missing {missing!r}")

    return order


def _annotations(cls: type, namespace: dict[str, Any]) -> dict[str, Any]:
    if "__annotations__" in namespace:
        return dict(namespace["__annotations__"])

    # Python 3.14 defers annotations. Field discovery must tolerate unresolved class names.
    if sys.version_info >= (3, 14):
        import annotationlib

        forward = annotationlib.Format.FORWARDREF
        return dict(annotationlib.get_annotations(cls, format=forward))

    return {}


def _is_class_var(annotation: Any) -> bool:
    return annotation is ClassVar or get_origin(annotation) is ClassVar


@dataclass_transform(field_specifiers=(dataclasses.field,))
class Struct(metaclass=_StructMeta):
    """Declare a slotted dataclass with binary storage defined by its annotations.

    Subclasses must inherit directly from Struct. Field defaults supply values omitted by older file versions.
    """

    __slots__ = ()

    _order: ClassVar[list[LayoutEntry | str]]
    _size: ClassVar[int | None]
    _place_first: ClassVar[tuple[str, ...]]
    _packed: ClassVar[bool]

    _layouts: ClassVar[dict[tuple[object, object], Layout]]
    _features: ClassVar[dict[str | LayoutEntry, Feature] | None]

    __dataclass_fields__: ClassVar[dict[str, dataclasses.Field[Any]]]

    @classmethod
    def read(
        cls,
        reader: BinaryReader,
        offset: int,
        *,
        base: int | None = None,
        version: Version | None = None,
        skipped: list[PysarCoreError] | None = None,
    ) -> Self:
        """Read a record without moving the reader's cursor. Errors include the nested field path.

        Args:
            base: Reference origin in bytes. Required for formats with relative pointers.
            version: File version used to choose fields. Required for version-dependent declarations.
            skipped: Collects the errors of table entries that tolerant table kinds skip and read as None. None
                reads strictly.
        """
        context = ReadContext(reader, base, version, skipped=skipped)
        try:
            item: Self = context.read(StructKind(cls), offset)
            return item
        except PysarCoreError as error:
            if error.struct_path:
                path = _path_text(error.struct_path)
                error.add_note(f"while reading {cls.__name__}{path}")

            raise

    def write(
        self,
        writer: BinaryWriter,
        *,
        base: int | None = None,
        placement: Placement = Placement.DEPTH_FIRST,
        version: Version | None = None,
    ) -> None:
        """Append the record and its reference targets. Errors include the active field path."""
        context = WriteContext(writer, base, placement, version)
        try:
            context.write(StructKind(type(self)), self)
        except PysarCoreError as error:
            if context.steps:
                path = _path_text(tuple(context.steps))
                error.add_note(f"while writing {type(self).__name__}{path}")

            raise

    @classmethod
    def from_bytes(
        cls, data: Buffer, offset: int = 0, *, byte_order: ByteOrder = ByteOrder.BIG, version: Version | None = None
    ) -> Self:
        reader = BinaryReader(data, byte_order)
        return cls.read(reader, offset, base=0, version=version)

    def to_bytes(self, *, byte_order: ByteOrder = ByteOrder.BIG, version: (Version | None) = None) -> bytes:
        writer = BinaryWriter(byte_order)
        self.write(writer, base=0, version=version)
        return writer.getvalue()


def _path_text(path: tuple[str | int, ...]) -> str:
    steps = (f"[{step}]" if isinstance(step, int) else f".{step}" for step in path)
    return "".join(steps)


class StructKind(Kind):
    def __init__(self, cls: type[Struct]) -> None:
        self.cls = cls

    def __eq__(self, other: object) -> bool:
        return isinstance(other, StructKind) and other.cls is self.cls

    def __hash__(self) -> int:
        return hash(self.cls)

    @property
    def layout(self) -> Layout:
        return layout_of(self.cls)

    @property
    def alignment(self) -> int:
        return self.layout.alignment

    def alignment_for(self, version: Version | None) -> int:
        return layout_of(self.cls, version).alignment

    @property
    def format(self) -> str | None:

        # Nested version-dependent fields can change size even when this version has a fixed format.
        if _features(self.cls):
            return None

        return self.layout.format

    @property
    def value_count(self) -> int:
        return self.layout.value_count

    def decode(self, context: ReadContext, values: tuple[Any, ...], offset: int) -> Any:
        return self.layout.decode(context, values, offset)

    def encode(self, context: WriteContext, value: Any, offset: int) -> tuple[Any, ...]:
        return self.layout.encode(context, value, offset)

    def read(self, context: ReadContext, offset: int) -> tuple[Any, int]:
        return _versioned_layout(self.cls, context.version).read(context, offset)

    def write(self, context: WriteContext, value: Any) -> None:
        layout = _versioned_layout(self.cls, context.version)
        _check_stored(layout, value)
        layout.write(context, value)


def kind_of(hint: Any) -> Kind:
    if get_origin(hint) is Annotated:
        outermost = hint.__metadata__[-1]
        if isinstance(outermost, Kind):
            return outermost

        # Annotated flattens nested metadata. Its last entry is the outermost wrapper.
        inner = _unwrapped(hint)
        if isinstance(outermost, Wrapper):
            return outermost.wrap(inner)

        if isinstance(outermost, int) and get_origin(inner) is tuple:
            return FixedArray(kind_of(get_args(inner)[0]), outermost)

    if get_origin(hint) is list:
        return CountedList(kind_of(get_args(hint)[0]))

    if isinstance(hint, type) and issubclass(hint, Struct):
        return StructKind(hint)

    raise TypeError(f"annotation {hint!r} has no binary layout")


def layout_of(cls: type[Struct], version: Version | None = None) -> Layout:
    """Cache the layout for a class and file version. None includes all declared features."""
    features = _features(cls)

    # Version equality ignores family. Feature availability still depends on it.
    key = (version, None if version is None else version.family)
    layout = cls._layouts.get(key)
    if layout is None:
        hints = _hints(cls)
        entries: list[LayoutEntry] = []
        missing: list[MissingField] = []
        for item in cls._order:
            feature = features.get(item)
            if isinstance(item, LayoutEntry):
                if version is None or _present(item, version):
                    entries.append(item)
            elif feature is None:
                entries.append(LayoutEntry(item, kind_of(hints[item])))
            elif version is not None and not feature.available_in(version):
                missing.append(MissingField(item, feature, version))
            else:
                entries.append(LayoutEntry(item, kind_of(_unwrapped(hints[item]))))

        size = cls._size if len(entries) == len(cls._order) else None
        layout = Layout(
            cls, entries, size, cls._place_first, packed=cls._packed, missing=tuple(missing), version=version
        )
        cls._layouts[key] = layout

    return layout


def size_of(cls: type[Struct], version: Version | None = None) -> int:
    """Return a fixed record size in bytes. Raises TypeError for variable-size layouts."""
    size = _versioned_layout(cls, version).size
    if size is None:
        raise TypeError(f"struct {cls.__name__!r} has variable size")

    return size


def offset_of(cls: type[Struct], name: str, version: Version | None = None) -> int:
    """Return a field's byte offset. Raises TypeError when preceding variable data makes it unknown."""
    layout = _versioned_layout(cls, version)
    if name not in layout.positions:
        raise TypeError(f"field {cls.__name__ + '.' + name!r} has no fixed byte offset")

    return layout.positions[name]


def _present(entry: LayoutEntry, version: Version) -> bool:
    return not isinstance(entry.kind, Padding) or entry.kind.present_in(version)


def _versioned_layout(cls: type[Struct], version: Version | None) -> Layout:
    if version is None and _features(cls):
        raise TypeError(f"struct {cls.__name__!r} requires a file version")

    return layout_of(cls, version)


def _check_stored(layout: Layout, item: Struct) -> None:
    for name, feature, version in layout.missing:
        check_unstored(item, name, feature, version)


def _hints(cls: type[Struct]) -> dict[str, Any]:
    return get_type_hints(cls, localns={cls.__name__: cls}, include_extras=True)


def _features(cls: type[Struct]) -> dict[str | LayoutEntry, Feature]:
    if cls._features is None:
        hints = _hints(cls)
        features: dict[str | LayoutEntry, Feature] = {}
        for item in cls._order:
            if isinstance(item, str):
                feature = _feature_of(hints[item])
            else:
                feature = item.kind.feature if isinstance(item.kind, Padding) else None

            if feature is not None:
                features[item] = feature

        cls._features = features

    return cls._features


def _feature_of(hint: Any) -> Feature | None:
    if get_origin(hint) is Annotated and isinstance(hint.__metadata__[-1], Feature):
        return hint.__metadata__[-1]

    return None


def _unwrapped(hint: Any) -> Any:

    base, *metadata = get_args(hint)
    return Annotated[base, *metadata[:-1]] if len(metadata) > 1 else base


S = TypeVar("S", bound=Struct)


def default_of(cls: type[Struct], name: str) -> Any:
    """Return a field default or call its default factory."""
    field = cls.__dataclass_fields__[name]
    if field.default_factory is not dataclasses.MISSING:
        return field.default_factory()

    return field.default


def converted(item: Struct, cls: type[S], **changes: Any) -> S:
    """Create another record type from shared fields and explicit replacements."""
    return cls(**(shared_fields(item, cls) | changes))


def shared_fields(item: Struct, cls: type[Struct]) -> dict[str, Any]:
    """Collect common fields without copying their values."""
    names = {member.name for member in dataclasses.fields(cls)}
    return {member.name: getattr(item, member.name) for member in dataclasses.fields(item) if member.name in names}


def unstored_error(name: str, feature: Feature, version: Version) -> WriteError:
    return WriteError(f"field {name!r} is unavailable in version {version}: {feature.description}")


def check_unstored(item: Struct, name: str, feature: Feature, version: Version) -> None:
    cls = type(item)
    if getattr(item, name) != default_of(cls, name):
        raise unstored_error(f"{cls.__name__}.{name}", feature, version)
