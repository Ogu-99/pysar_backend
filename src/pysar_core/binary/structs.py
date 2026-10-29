import dataclasses
import sys
from typing import (
    Annotated,
    Any,
    ClassVar,
    Self,
    TypeVar,
    dataclass_transform,
    get_args,
    get_origin,
    get_type_hints,
)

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
from pysar_core.binary.layouts import LayoutEntry, Layout, MissingField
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

#
# TODO: document this properly !!!!
# TODO: this is actual important stuff !!!!
# maybe even make this a proper library some day...

# Define the class setup of our customized binary layout classes
# This is fun and cool since Python 3.14

class _ClassBody(dict[str, Any]):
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

    def __new__(
        mcls,
        name: str,
        bases: tuple[type, ...],
        namespace: dict[str, Any],
        **kwargs: Any,
    ) -> Any:
        size = kwargs.pop("size", None)
        place_first = tuple(kwargs.pop("place_first", ()))
        packed = bool(kwargs.pop("packed", False))

        if kwargs:
            raise TypeError(f"{name} got unknown struct options: {', '.join(kwargs)}. "
                            f"Valid options are size, place_first, packed")

        cls: Any = super().__new__(mcls, name, bases, dict(namespace))

        # Struct itself and the copy dataclass(slots=True) makes have no layout
        if not isinstance(namespace, _ClassBody) or not any(isinstance(base, _StructMeta) for base in bases):
            return cls

        if any(isinstance(base, _StructMeta) and base is not Struct for base in bases):
            raise TypeError(f"{name} must inherit directly from Struct")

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
                raise TypeError(f"{name}.{key} is assigned twice")

            order.append(key)
            seen.add(key)
        elif isinstance(value, Kind) and not value.is_field:
            order.append(LayoutEntry(key, value))
            if vars(cls).get(key) is value:
                delattr(cls, key)

    missing = [
        key
        for key, annotation in annotations.items()
        if key not in seen and not _is_class_var(annotation)
    ]
    if missing:
        fields = ", ".join(missing)
        message = f"{name}: every field needs a default value, add one to {fields}"
        raise TypeError(message)

    return order


def _annotations(cls: type, namespace: dict[str, Any]) -> dict[str, Any]:
    if "__annotations__" in namespace:
        return dict(namespace["__annotations__"])

    # Since Python 3.14 annotations are evaluated lazily
    # Forward references stay unresolved here which is fine
    # because only the names and ClassVar matter.
    if sys.version_info >= (3, 14):
        import annotationlib

        forward = annotationlib.Format.FORWARDREF
        return dict(annotationlib.get_annotations(cls, format=forward))

    # Before that, a class without annotations has none in its body
    return {}


def _is_class_var(annotation: Any) -> bool:
    return annotation is ClassVar or get_origin(annotation) is ClassVar


@dataclass_transform(field_specifiers=(dataclasses.field,))
class Struct(metaclass=_StructMeta):
    """Base class of binary structs"""

    __slots__ = ()

    # The class body in order
    _order: ClassVar[list[LayoutEntry | str]]
    _size: ClassVar[int | None]
    _place_first: ClassVar[tuple[str, ...]]
    _packed: ClassVar[bool]

    # The layouts compiled so far by version and its family + the fields
    # and padding that depend on the version.
    _layouts: ClassVar[dict[tuple[object, object], Layout]]
    _features: ClassVar[dict[str | LayoutEntry, Feature] | None]

    # What dataclasses.dataclass() records for every subclass.
    __dataclass_fields__: ClassVar[dict[str, dataclasses.Field[Any]]]

    @classmethod
    def read(
            cls,
            reader: BinaryReader,
            offset: int,
            *,
            base: int | None = None,
            version: Version | None = None,
    ) -> Self:
        context = ReadContext(reader, base, version)
        try:
            item: Self = context.read(StructKind(cls), offset)
            return item
        except PysarCoreError as error:
            if error.struct_path:
                path = _path_text(error.struct_path)
                error.add_note(f"While reading {cls.__name__}{path}")

            raise

    def write(
        self,
        writer: BinaryWriter,
        *,
        base: int | None = None,
        placement: Placement = Placement.DEPTH_FIRST,
        version: Version | None = None,
    ) -> None:
        context = WriteContext(writer, base, placement, version)
        try:
            context.write(StructKind(type(self)), self)
        except PysarCoreError as error:
            if context.steps:
                path = _path_text(tuple(context.steps))
                error.add_note(f"While writing {type(self).__name__}{path}")

            raise

    @classmethod
    def from_bytes(
        cls,
        data: Buffer,
        offset: int = 0,
        *,
        byte_order: ByteOrder = ByteOrder.BIG,
        version: Version | None = None,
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


########
########
########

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
        # The fields of a struct that depends on the version aren't fixed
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

        # Annotated flattens nested annotations.
        # The last entry wraps all the ones before it,
        # i.e. Ref[Table[X]] is a reference to a table of X.
        inner = _unwrapped(hint)
        if isinstance(outermost, Wrapper):
            return outermost.wrap(inner)

        # Annotated[tuple[s16, ...], 16] is an array of exactly 16 values
        if isinstance(outermost, int) and get_origin(inner) is tuple:
            return FixedArray(kind_of(get_args(inner)[0]), outermost)

    if get_origin(hint) is list:
        return CountedList(kind_of(get_args(hint)[0]))

    if isinstance(hint, type) and issubclass(hint, Struct):
        return StructKind(hint)

    raise TypeError(f"{hint!r} has no binary layout")


def layout_of(cls: type[Struct], version: Version | None = None) -> Layout:
    features = _features(cls)
    # Even without direct features, nested structs may change alignment with
    # the version. Families that share a format count their versions apart.
    key = (version, None if version is None else version.family)
    layout = cls._layouts.get(key)
    if layout is None:
        hints = _hints(cls)
        entries: list[LayoutEntry] = []
        missing: list[MissingField] = []
        for item in cls._order:
            feature = features.get(item)
            if isinstance(item, LayoutEntry):
                # Padding that the version doesn't have takes no room
                if version is None or _present(item, version):
                    entries.append(item)
            elif feature is None:
                entries.append(LayoutEntry(item, kind_of(hints[item])))
            elif version is not None and not feature.available_in(version):
                missing.append(MissingField(item, feature, version))
            else:
                entries.append(LayoutEntry(item, kind_of(_unwrapped(hints[item]))))

        # The declared size is that of the struct with everything it stores
        size = cls._size if len(entries) == len(cls._order) else None
        layout = Layout(
            cls,
            entries,
            size,
            cls._place_first,
            packed=cls._packed,
            missing=tuple(missing),
            version=version,
        )
        cls._layouts[key] = layout

    return layout


def size_of(cls: type[Struct], version: Version | None = None) -> int:
    size = _versioned_layout(cls, version).size
    if size is None:
        raise TypeError(f"{cls.__name__} has a dynamic size")

    return size


def offset_of(cls: type[Struct], name: str, version: Version | None = None) -> int:
    layout = _versioned_layout(cls, version)
    if name not in layout.positions:
        raise TypeError(f"{cls.__name__}.{name} has no fixed position")

    return layout.positions[name]


def _present(entry: LayoutEntry, version: Version) -> bool:
    return not isinstance(entry.kind, Padding) or entry.kind.present_in(version)


def _versioned_layout(cls: type[Struct], version: Version | None) -> Layout:
    if version is None and _features(cls):
        raise TypeError(f"{cls.__name__} depends on the version of its file")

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
    """Return an Annotated type without its outermost annotation"""
    base, *metadata = get_args(hint)
    return Annotated[base, *metadata[:-1]] if len(metadata) > 1 else base


S = TypeVar("S", bound=Struct)


def default_of(cls: type[Struct], name: str) -> Any:
    """Return the default value of a field"""
    field = cls.__dataclass_fields__[name]
    if field.default_factory is not dataclasses.MISSING:
        return field.default_factory()

    return field.default


def converted(item: Struct, cls: type[S], **changes: Any) -> S:
    return cls(**(shared_fields(item, cls) | changes))


def shared_fields(item: Struct, cls: type[Struct]) -> dict[str, Any]:
    names = {member.name for member in dataclasses.fields(cls)}
    return {
        member.name: getattr(item, member.name)
        for member in dataclasses.fields(item)
        if member.name in names
    }


def unstored_error(name: str, feature: Feature, version: Version) -> WriteError:
    message = f"{name} holds {feature.description}"
    return WriteError(f"{message}, which version {version} doesn't store")


def check_unstored(item: Struct, name: str, feature: Feature, version: Version) -> None:
    cls = type(item)
    if getattr(item, name) != default_of(cls, name):
        raise unstored_error(f"{cls.__name__}.{name}", feature, version)
