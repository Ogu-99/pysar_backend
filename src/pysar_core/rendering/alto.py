import copy
import threading
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pysar_core.codec.audio import Audio
from pysar_core.errors import PysarCoreError, UnsupportedError
from pysar_core.game_audio.alto.catalog import Node
from pysar_core.game_audio.alto.conditions import Scalar
from pysar_core.game_audio.alto.runtime import Action, Runtime
from pysar_core.platform import Family
from pysar_core.rendering import _engine
from pysar_core.rendering.engine import DEFAULT_PAN_CURVE, DEFAULT_PAN_MODE, Renderer
from pysar_core.rendering.stream import StreamRenderer
from pysar_core.rendering.systems import SOUND_SYSTEMS
from pysar_core.sounds import Stream
from pysar_core.sounds.timing import Duration

if TYPE_CHECKING:
    from pysar_core.game_audio.alto.project import Layer, Project


@dataclass(slots=True)
class _Ramp:
    start: float
    end: float
    time: float
    seconds: float

    def at(self, time: float) -> float:
        if self.seconds <= 0:
            return self.end
        fraction = min(1.0, max(0.0, (time - self.time) / self.seconds))
        return self.start + (self.end - self.start) * fraction


@dataclass(slots=True)
class _Voice:
    layer: "Layer"
    tracks: list[StreamRenderer]
    gain: _Ramp
    track_volumes: tuple[float, ...]
    volume: float
    stopping: bool = False


class LiveRenderer(Renderer):
    def __init__(
        self,
        project: "Project",
        event: str,
        properties: Mapping[str, Scalar] | None = None,
        *,
        seed: int = 0,
    ) -> None:
        super().__init__(
            1.0, DEFAULT_PAN_MODE, DEFAULT_PAN_CURVE, SOUND_SYSTEMS[Family.ALTO]
        )

        self._project = project
        self._event = event
        self._layers: dict[str, Layer] = {}
        self._streams: OrderedDict[str, Stream] = OrderedDict()
        self._voices: dict[int, _Voice] = {}
        self._lock = threading.Lock()
        self._pending: list[tuple[int, dict[str, Scalar]] | None] = []
        self._revision = 0
        self._applied_revision = 0
        self._loaded = False
        self._failure: Exception | None = None
        self._stop_requested = False
        self._runtime = Runtime(
            project.catalog, event, properties, seed=seed, duration=self._duration
        )

        self._problems: list[str] = []
        self._warnings = [
            "Game bus routing, ducking and spatial mixing are not simulated."
        ]

        if any(
            node.settings.get("SyncGroupHash") for node in self._runtime.event.nodes
        ):
            self._warnings.append(
                "Sync groups are not simulated: new recordings begin at StartOffset; "
                "continuing layers keep their playback position."
            )

        self._snapshot: dict[str, object] = {}
        self._publish()

    @property
    def finished(self) -> bool:
        return self._failure is not None or (
            self._loaded and self._runtime.finished and not self._voices
        )

    def loop_end(self, loops: int) -> int | None:
        return None

    def loop_samples(self, loops: int) -> int | None:
        return None

    def update(self, properties: Mapping[str, Scalar]) -> int:
        with self._lock:
            if self._stop_requested or self._snapshot.get("ended"):
                raise ValueError("The live event has ended.")

            values = dict(properties)
            self._runtime.catalog.property_values(self._event, values)
            self._revision += 1
            self._pending.append((self._revision, values))
            return self._revision

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            return copy.deepcopy(self._snapshot)

    def stop(self) -> None:
        with self._lock:
            if not self._stop_requested:
                self._stop_requested = True
                self._pending.append(None)

    def load(self) -> None:
        if self._failure is not None:
            raise self._failure
        if self._loaded:
            return
        try:
            self._apply(self._runtime.advance(0.0))
            self._loaded = True
        except (PysarCoreError, ValueError, OverflowError, OSError) as error:
            self._fail(error)
            raise
        finally:
            self._publish()

    def _fail(self, error: Exception) -> None:
        self._failure = error
        self._problems.append(str(error))

        for voice in self._voices.values():
            for track in voice.tracks:
                track.stop()
        self._voices.clear()

        with self._lock:
            self._stop_requested = True
            self._pending.clear()

    def _duration(self, node: Node) -> Duration:
        if node.id not in self._layers:
            self._layers[node.id] = self._project.live_layer(self._event, node)
        return self._project.layer_duration(self._layers[node.id])

    def _start(self, action: Action) -> None:
        if action.node_id not in self._layers:
            node = next(n for n in self._runtime.event.nodes if n.id == action.node_id)
            self._duration(node)

        layer = self._layers[action.node_id]
        if action.node_id not in self._streams:
            self._streams[action.node_id] = self._project.layer_stream(layer)

        self._streams.move_to_end(action.node_id)
        while len(self._streams) > 4:
            self._streams.popitem(last=False)

        stream = _offset(self._streams[action.node_id], action.offset * layer.pitch)
        tracks = [
            StreamRenderer(
                stream,
                tracks=1 << i,
                volume=layer.volume,
                pitch=layer.pitch,
                system=self.system,
            )
            for i in range(len(stream.tracks))
        ]

        gain = _Ramp(
            0.0 if action.fade_seconds else 1.0,
            1.0,
            action.time,
            action.fade_seconds,
        )

        self._voices[action.instance] = _Voice(
            layer, tracks, gain, action.track_volumes, action.volume
        )

    def _apply(self, actions: tuple[Action, ...]) -> None:
        for action in actions:
            if action.fade_seconds and action.fade_curve != "Linear":
                raise UnsupportedError(
                    f"Live rendering does not support fade curve {action.fade_curve!r}."
                )

            if action.kind == "start":
                self._start(action)
                continue

            voice = self._voices.get(action.instance)
            if voice is None:
                continue

            if action.kind == "stop":
                current = voice.gain.at(action.time)
                voice.gain = _Ramp(current, 0.0, action.time, action.fade_seconds)
                voice.stopping = True
            else:
                voice.volume = action.volume
                voice.track_volumes = action.track_volumes

    def render(self, frames: int) -> bytes:
        if type(frames) is not int or frames < 0:
            raise ValueError("The frame count must be a nonnegative integer.")

        self.load()
        output: list[bytes] = []
        try:
            for _ in range(frames):
                time = self.frame * self.system.frame_seconds
                self._apply(self._runtime.advance(time))

                with self._lock:
                    pending, self._pending = self._pending, []

                for command in pending:
                    if command is None:
                        self._mark_stopped()
                        self._apply(self._runtime.stop())
                    else:
                        revision, properties = command
                        self._apply(self._runtime.update(properties))
                        self._applied_revision = revision

                end = time + self.system.frame_seconds
                parts = []

                for instance, voice in tuple(self._voices.items()):
                    if voice.stopping and time >= voice.gain.time + voice.gain.seconds:
                        for track in voice.tracks:
                            track.stop()
                        del self._voices[instance]
                        continue

                    for index, track in enumerate(voice.tracks):
                        data = track.render(1)
                        data += bytes(self._frame_size - len(data))
                        level = (
                            voice.track_volumes[index]
                            if index < len(voice.track_volumes)
                            else 1.0
                        )
                        parts.append(
                            (
                                data,
                                voice.gain.at(time) * voice.volume * level,
                                voice.gain.at(end) * voice.volume * level,
                            )
                        )

                    if all(track.finished for track in voice.tracks):
                        del self._voices[instance]

                if self.finished and not parts:
                    break

                output.append(_engine.mix_float(parts, self.system.frame_samples))
                self.frame += 1

        except (PysarCoreError, ValueError, OverflowError, OSError) as error:
            self._fail(error)
            raise
        finally:
            self._publish()

        return b"".join(output)

    def _publish(self) -> None:
        snapshot: dict[str, object] = {
            "revision": self._applied_revision,
            "elapsed": self.frame * self.system.frame_seconds,
            "active": [
                {
                    "nodeId": voice.layer.node_id,
                    "key": voice.layer.key,
                    "assetName": voice.layer.asset_name,
                    "volume": voice.gain.at(self.frame * self.system.frame_seconds)
                    * voice.volume
                    * voice.layer.volume,
                }
                for voice in self._voices.values()
            ],
            "waiting": list(self._runtime.waiting),
            "properties": dict(self._runtime.properties),
            "problems": list(dict.fromkeys((*self._runtime.problems, *self._problems))),
            "warnings": self._warnings.copy(),
            "ended": self.finished,
        }
        with self._lock:
            self._snapshot = snapshot


def _offset(stream: Stream, seconds: float) -> Stream:
    if seconds <= 0:
        return stream

    audio = stream.audio
    position = round(seconds * audio.sample_rate)
    loop = audio.loop

    if loop is not None and position >= loop[0]:
        start, end = loop
        position = start + (position - start) % (end - start)
        channels = [
            channel[position:end] + channel[start:position]
            for channel in audio.channels
        ]
        loop = (0, end - start)
    else:
        position = min(position, audio.sample_count)
        channels = [channel[position:] for channel in audio.channels]
        if loop is not None:
            loop = (loop[0] - position, loop[1] - position)

    return Stream(Audio(channels, audio.sample_rate, loop), stream.tracks)
