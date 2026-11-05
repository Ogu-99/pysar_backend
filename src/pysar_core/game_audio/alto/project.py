import math
import threading
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.formats import bars, bwav, byml, slink, zstd
from pysar_core.game_audio.alto.catalog import (
    Catalog,
    Node,
    Selection,
    is_finite_number,
    read_bgm,
)
from pysar_core.game_audio.alto.conditions import Scalar
from pysar_core.handles import Archive, StreamSound
from pysar_core.handles.opening import open_audio_collection
from pysar_core.model import sources
from pysar_core.platform import Family
from pysar_core.rendering.engine import Renderer
from pysar_core.rendering.mixing import MixRenderer
from pysar_core.rendering.stream import StreamRenderer
from pysar_core.rendering.systems import SOUND_SYSTEMS
from pysar_core.sounds import Stream
from pysar_core.sounds.alto import stream_of
from pysar_core.sounds.timing import Duration

if TYPE_CHECKING:
    from pysar_core.rendering.alto import LiveRenderer


CACHED_COLLECTIONS = 4

CONTEXT_PARAMETERS = frozenset(
    {
        "GroupName",
        "BitFlag",
        "Priority",
        "DopplerFactor",
        "Bone",
        "DistanceParamSetName",
        "OutDisplayAttenuationCurve",
        "OutDisplayEffectEnable",
        "PitchDownAtSlow",
        "ActorFollowBgm",
        "SoundSourceSize",
        "SoundShape",
        "XOffset",
        "YOffset",
        "LimitType",
        "LimitNum",
        "RequestLimitNum",
        "IsPauseAtEvent",
        "UseNormalListenerForWorldMap",
        "DepthSideEffectEnable",
        "IsForceDisplayCenterPos",
        "IsDifferentAssetFromRemote",
        "PlayableSoundNum",
        "IsDisableOcclusion",
        "StereoSourceSize",
        "IsDisableStereoSourceRotate",
        "IsDisableCulling",
        "DistanceDucking",
        "Directivity",
        "ManualDucking",
        "ManualDuckingTime",
    }
)


@dataclass(frozen=True, slots=True)
class Layer:
    key: str
    asset_name: str
    path: Path | None
    volume: float
    pitch: float
    track_volumes: tuple[float, ...]
    node_id: str
    recording_name: str | None = None


@dataclass(frozen=True, slots=True)
class Plan:
    event: str
    selection: Selection
    layers: tuple[Layer, ...]
    problems: tuple[str, ...]
    warnings: tuple[str, ...]

    @property
    def waiting(self) -> tuple[str, ...]:
        return self.selection.waiting


class Project:
    def __init__(self, root: Path, catalog: Catalog, links: slink.Slink) -> None:
        self.root, self.catalog, self.links = root, catalog, links
        self._defaults = {
            definition.name: definition.default
            for definition in links.asset_definitions
        }
        self._recordings: dict[str, list[Path]] = {}
        self._bars_paths: list[Path] = []
        self._bars_names: dict[Path, frozenset[str]] = {}
        self._collections: OrderedDict[Path, Archive] = OrderedDict()
        self._collection_lock = threading.Lock()
        self._users: dict[str, slink.User] = {}

        sound = root / "Sound"
        for path in sorted(sound.rglob("*")):
            if path.suffix.lower() == ".bwav" and path.is_file():
                self._recordings.setdefault(path.stem, []).append(path)
            elif path.name.lower().endswith((".bars", ".bars.zs")) and path.is_file():
                self._bars_paths.append(path)

        self._resource_lists = _resource_lists_in(sound / "ResourceListPack")

    @classmethod
    def open(cls, path: Path) -> "Project":
        path = Path(path).resolve()
        root = path.parent if path.name == "Sound" else path

        bgm = _single_file(root / "Sound/Bgm", ("*Product*.byml.zs", "*Product*.byml"), "BGM catalog")
        links = _single_file(root / "SLink2", ("*Product*.bslnk.zs", "*Product*.bslnk"), "SLink database")

        link_data = links.read_bytes()
        if zstd.is_zstd(link_data):
            link_data = zstd.decompress(link_data)

        return cls(root, read_bgm(bgm.read_bytes()), slink.read(link_data))

    def select(
        self,
        event: str,
        properties: Mapping[str, Scalar] | None = None,
        *,
        seed: int = 0,
    ) -> Plan:
        definition = self.catalog.events[event]
        selection = self.catalog.select(event, properties, seed=seed)

        problems = list(selection.problems)
        warnings = ["Initial layers only; live transitions, fades and the game's bus/spatial mix are not simulated."]

        user = self._slink_user(definition.user_name)
        layers = []
        if user is None:
            problems.append(f"SLink user {definition.user_name!r} is missing.")
            return Plan(event, selection, (), tuple(problems), tuple(warnings))

        nodes = {node.id: node for node in definition.nodes}
        for asset in selection.assets:
            try:
                layer = self.live_layer(event, nodes[asset.node_id])
            except (FormatError, UnsupportedError) as error:
                problems.append(str(error))
                continue
            _check_preview_timing(nodes[asset.node_id], problems)
            track_volumes = []

            for level in asset.track_volumes:
                value = (selection.properties.get(level) if isinstance(level, str) else level)

                if not is_finite_number(value) or value < 0:
                    problems.append(f"Asset {asset.key!r} has an invalid track volume.")
                    break

                track_volumes.append(float(value))
            volume = asset.volume * layer.volume
            if not math.isfinite(volume) or volume < 0:
                problems.append(f"Asset {asset.key!r} requires a finite nonnegative combined volume.")

            layers.append(replace(layer, volume=volume, track_volumes=tuple(track_volumes)))

        if not layers and not problems:
            problems.append("The current property values select no recording layers.")
        return Plan(
            event,
            selection,
            tuple(layers),
            tuple(dict.fromkeys(problems)),
            tuple(warnings))

    def duration(self, plan: Plan) -> Duration:
        self._check_plan(plan)
        timings = [self.layer_duration(layer) for layer in plan.layers if layer.volume > 0]

        if not timings:
            raise UnsupportedError("All selected layers are muted.")

        lead = timings[0]
        for other in timings[1:]:
            if not _same_duration(lead, other):
                raise UnsupportedError("Selected layers have different lengths or loops."
                                       "Combined timing is not supported yet.")
        return lead

    def renderer(self, plan: Plan) -> Renderer:
        self.duration(plan)
        renderers = []
        for layer in plan.layers:
            if layer.volume <= 0:
                continue
            stream = self.layer_stream(layer)
            renderers.append(
                StreamRenderer(
                    stream,
                    tracks=(1 << len(stream.tracks)) - 1,
                    volume=layer.volume,
                    pitch=layer.pitch,
                    track_volumes=layer.track_volumes,
                    system=SOUND_SYSTEMS[Family.ALTO])
            )

        lead, *others = renderers
        return MixRenderer(lead, others) if others else lead

    def live_renderer(
        self,
        event: str,
        properties: Mapping[str, Scalar] | None = None,
        *,
        seed: int = 0,
    ) -> "LiveRenderer":
        from pysar_core.rendering.alto import LiveRenderer

        return LiveRenderer(self, event, properties, seed=seed)

    def live_layer(self, event: str, node: Node) -> Layer:
        definition = self.catalog.events[event]
        user = self._slink_user(definition.user_name)

        if user is None:
            raise UnsupportedError(f"SLink user {definition.user_name!r} is missing.")
        if node.asset_key is None:
            raise FormatError(f"Asset node {node.id!r} has no SLink key.")

        call = user.find(node.asset_key)
        if call is None:
            raise UnsupportedError(f"SLink user {user.name!r} has no call {node.asset_key!r}.")

        if call.container is not None:
            raise UnsupportedError(
                f"SLink call {call.key!r} uses a {call.container.name} container, "
                f"which cannot play as a single recording.")

        name = call.asset_name
        if not name:
            raise UnsupportedError(f"SLink call {call.key!r} has no recording name.")

        problems: list[str] = []
        volume = _parameter_number(call, "Volume", problems)
        pitch = _parameter_number(call, "Pitch", problems)
        self._check_parameters(call, problems)

        if volume < 0 or pitch <= 0:
            problems.append(
                f"SLink call {call.key!r} requires nonnegative volume "
                "and positive pitch.")

        if problems:
            raise UnsupportedError(" ".join(problems))

        path, recording = self._find_recording(user.name, name)
        return Layer(call.key, name, path, volume, pitch, (), node.id, recording)

    def _check_plan(self, plan: Plan) -> None:
        if plan.problems:
            raise UnsupportedError(" ".join(plan.problems))
        if not plan.layers:
            raise UnsupportedError("The event has no selected recording layers.")

    def _slink_user(self, name: str) -> slink.User | None:
        if name not in self._users:
            user = self.links.user(name)
            if user is None:
                return None
            self._users[name] = user
        return self._users[name]

    def _check_parameters(self, call: slink.Call, problems: list[str]) -> None:
        for name, parameter in call.parameters.items():
            if name in ("AssetName", "RuntimeAssetName", "Volume", "Pitch"):
                continue
            if parameter.value == self._defaults.get(name):
                continue
            if name in CONTEXT_PARAMETERS:
                continue
            problems.append(
                f"SLink call {call.key!r} uses a nondefault {name} value, which is not supported in preview.")

    def _find_recording(self, user: str, name: str) -> tuple[Path, str | None]:
        matches = self._recordings.get(name, [])
        if len(matches) == 1:
            return matches[0], None
        if len(matches) > 1:
            raise UnsupportedError(f"Recording {name!r} is ambiguous because {len(matches)} files match its name.")

        allowed = self._resource_lists.get(user)
        candidates = self._bars_paths

        if allowed is not None:
            candidates = [
                path
                for path in candidates
                if (path.stem if path.suffix.lower() == ".zs" else path.name) in allowed
            ]

        matches = []
        for path in candidates:
            if path not in self._bars_names:
                data = path.read_bytes()
                if zstd.is_zstd(data):
                    data = zstd.decompress(data)
                contents = bars.read(data)
                self._bars_names[path] = frozenset(
                    entry.name for entry in contents.entries
                )
            if name in self._bars_names[path]:
                matches.append(path)

        if not matches:
            raise UnsupportedError(f"Recording {name!r} is missing from this project's Sound resources.")
        if len(matches) > 1:
            raise UnsupportedError(f"Recording {name!r} occurs in multiple BARS resources.")

        return matches[0], name

    def _recording_sound(self, layer: Layer) -> StreamSound:
        assert layer.path is not None and layer.recording_name is not None
        path = layer.path

        with self._collection_lock:
            archive = self._collections.get(path)
            if archive is None:
                archive = open_audio_collection(path)
                self._collections[path] = archive
            self._collections.move_to_end(path)
            while len(self._collections) > CACHED_COLLECTIONS:
                self._collections.popitem(last=False)

        matches = [sound for sound in archive.sounds if sound.name == layer.recording_name]

        if len(matches) != 1 or not isinstance(matches[0], StreamSound):
            raise FormatError(f"BARS recording {layer.recording_name!r} is absent or ambiguous.")

        return matches[0]

    def layer_stream(self, layer: Layer) -> Stream:
        if layer.path is None:
            raise UnsupportedError(f"Recording {layer.asset_name!r} is unresolved.")

        if layer.recording_name is None:
            return stream_of(bwav.read(layer.path.read_bytes()))

        sound = self._recording_sound(layer)
        return sources.stream_of(sound.archive.model, sound.item, sound.archive.external_files)

    def layer_duration(self, layer: Layer) -> Duration:
        if layer.path is None:
            raise UnsupportedError(f"Recording {layer.asset_name!r} is unresolved.")

        if layer.recording_name is None:
            duration = _bwav_duration(layer.path)
        else:
            duration = self._recording_sound(layer).duration()

        seconds = (duration.seconds / layer.pitch if duration.seconds is not None else None)
        loop = (
            (duration.loop[0] / layer.pitch, duration.loop[1] / layer.pitch)
            if duration.loop
            else None
        )

        return Duration(seconds, loop)


def _resource_lists_in(folder: Path) -> dict[str, tuple[str, ...]]:
    paths = sorted(
        path
        for pattern in ("*Product*.byml", "*Product*.byml.zs")
        for path in folder.glob(pattern)
        if path.is_file()
    )

    if not paths:
        return {}

    if len(paths) > 1:
        raise UnsupportedError(
            f"Found {len(paths)} Alto resource lists in {folder}. "
            "Cannot choose which resources belong to each SLink user."
        )

    data = paths[0].read_bytes()
    if zstd.is_zstd(data):
        data = zstd.decompress(data)

    document = byml.read(data).root
    if not isinstance(document, dict):
        raise FormatError("The Alto resource list must be a dictionary.")

    table = document.get("BarslistTable", document)
    if not isinstance(table, dict):
        raise FormatError("The Alto BARS resource table must be a dictionary.")

    resources = {}
    for user, value in table.items():
        names = value.get("Bars") if isinstance(value, dict) else value
        if not isinstance(names, list) or not all(
            isinstance(name, str) for name in names
        ):
            raise FormatError(
                f"The Alto resource list for {user!r} must contain BARS filenames."
            )
        resources[user] = tuple(str(name) for name in names)

    return resources


def _single_file(folder: Path, patterns: tuple[str, ...], label: str) -> Path:
    found = sorted(
        {p for pattern in patterns for p in folder.glob(pattern) if p.is_file()}
    )

    if len(found) != 1:
        raise UnsupportedError(f"Expected one {label} in {folder}, but found {len(found)}.")

    return found[0]


def _parameter_number(call: slink.Call, name: str, problems: list[str]) -> float:
    parameter = call.parameters.get(name)
    value = parameter.value if parameter else 1.0
    if not is_finite_number(value):
        problems.append(
            f"SLink call {call.key!r} requires a finite numeric {name}, "
            f"but its value is {value!r}."
        )
        return 1.0
    return float(value)


def _check_preview_timing(node: Node, problems: list[str]) -> None:
    problems.extend(
        f"Asset {node.asset_key!r} setting {name} must be a boolean."
        for name in ("IsDurationAuto", "IsDurationInfinity")
        if name in node.settings and not isinstance(node.settings[name], bool)
    )

    for key in ("StartOffset", "FadeInTime"):
        value = node.settings.get(key)
        if value is None:
            continue
        amount = value.get("Value") if isinstance(value, dict) else value
        if not is_finite_number(amount):
            problems.append(
                f"Asset {node.asset_key!r} setting {key} "
                "requires a finite numeric value."
            )
        elif abs(amount) > 1e-9:
            problems.append(
                f"Asset {node.asset_key!r} has a nonzero {key}, "
                "which requires timeline playback."
            )

    if node.settings.get("IsDurationAuto") is False:
        problems.append(
            f"Asset {node.asset_key!r} has an explicit duration, "
            "which requires timeline playback."
        )

    if node.settings.get("IsDurationInfinity") is True:
        problems.append(
            f"Asset {node.asset_key!r} has an infinite duration, "
            "which requires timeline playback."
        )


def _bwav_duration(path: Path) -> Duration:
    with path.open("rb") as source:
        metadata = bwav.read_metadata(source)
    channel = metadata.channels[0]

    if metadata.prefetch or channel.original_sample_count != channel.sample_count:
        raise UnsupportedError(f"{path.name} contains only partial recording data.")

    rate = channel.sample_rate
    loop = channel.loop
    return Duration(
        (loop[1] if loop else channel.original_sample_count) / rate,
        (loop[0] / rate, loop[1] / rate) if loop else None,
    )


def _same_duration(left: Duration, right: Duration) -> bool:
    if left.seconds is None or right.seconds is None:
        return False
    if not math.isclose(left.seconds, right.seconds, rel_tol=0.0, abs_tol=1e-7):
        return False
    if left.loop is None or right.loop is None:
        return left.loop == right.loop

    return all(
        math.isclose(a, b, rel_tol=0.0, abs_tol=1e-7)
        for a, b in zip(left.loop, right.loop, strict=True)
    )
