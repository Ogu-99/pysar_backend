"""Run JAudio1 sequences and sound-effect port requests.

Jai1Player configures the native interpreter for a JAudio1 dialect. PortRequest supplies the game-side port writes used
by sound-effect engines. Track snapshots remain compatible with the shared sequence playback interface.
"""

import weakref
from array import array
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from pysar_core.errors import UnsupportedError
from pysar_core.sequence.commands import Command
from pysar_core.sequence.jaiseq import _core, native
from pysar_core.sequence.jaiseq.bytecode import Sequence
from pysar_core.sequence.jaiseq.jaudio1 import clock as clock1
from pysar_core.sequence.jaiseq.jaudio1.dialect import JAUDIO1
from pysar_core.sequence.jaiseq.jaudio1.oscillators import TrackOscillator
from pysar_core.sequence.jaiseq.jaudio1.registers import Jai1Random
from pysar_core.sequence.jaiseq.jaudio1.stored import read_command
from pysar_core.sequence.jaiseq.jaudio1.tracks import Jai1Track, TimedParam
from pysar_core.sequence.jaiseq.native_tracks import tracks_of
from pysar_core.sequence.jaiseq.player import DSP_VOICES, Bytecode, JaiPlayer
from pysar_core.sequence.jaiseq.registers import U16
from pysar_core.sequence.jaiseq.tracks import MAX_CHILDREN, JaiTrack
from pysar_core.sequence.voices import NoInstruments, VoiceModel

TRACK_POOL = 256

_HANDLED = frozenset(
    {*range(0xC1, 0xD3), 0xD4, 0xD5, 0xD6, 0xD7, 0xD8, 0xD9, 0xDA}
    | {0xDD, 0xDE, 0xDF, 0xE0, 0xE1, 0xE2, 0xE3, 0xE4, 0xE7, 0xE8, 0xEA, 0xEB, 0xEC}
    | {0xEF, 0xF0, 0xF1, 0xF2, 0xFD, 0xFE, 0xFF}
) - {0xD0}

_starts: dict[int, tuple["weakref.ref[Bytecode]", bytes, bytes]] = {}


@dataclass(frozen=True)
class PortRequest:
    path: tuple[int, ...]
    ports: Mapping[int, int] = field(default_factory=dict)
    done: tuple[int, int] | None = None


class Jai1Player(JaiPlayer):
    _random_name = "random1"

    def __init__(
        self,
        sequence: Sequence | Bytecode,
        start: str | Command,
        *,
        muted: Collection[int] | None = None,
        ports: Mapping[int, int] | None = None,
        sync_answers: Mapping[int, int] | None = None,
        random: Jai1Random | None = None,
        request: PortRequest | None = None,
        voices: VoiceModel | None = None,
        voice_limit: int = DSP_VOICES,
        ends_reported: bool = False,
    ) -> None:
        if voice_limit <= 0:
            raise ValueError(f"voice_limit must be positive, got {voice_limit!r}")

        if sync_answers is not None:
            raise UnsupportedError("sync_cpu replies are unsupported for JAudio1 playback")

        native.setup()
        code = sequence if isinstance(sequence, Bytecode) else Bytecode(sequence)
        dialect = code.sequence.dialect
        if dialect.generation != 1:
            raise ValueError(f"expected a JAudio1 sequence for Jai1Player, got generation {dialect.generation!r}")

        if dialect.reader is not read_command or not native.same_operands(dialect, JAUDIO1, _HANDLED):
            raise ValueError(f"dialect {dialect.name!r} has operand layouts unsupported by Jai1Player")

        if random is not None and type(random) is not Jai1Random:
            raise TypeError(f"expected Jai1Random for random, got {type(random).__name__!r}")

        self.voice_model = voices if voices is not None else NoInstruments()
        self.ends_reported = ends_reported
        self.code = code
        self._start_position = code.start_of(start)
        self.muted = frozenset(muted or ())
        self.ports = dict(ports or {})
        for port, value in self.ports.items():
            if not 0 <= port < MAX_CHILDREN or not 0 <= value <= U16:
                raise ValueError(
                    f"port assignment {port!r}: {value!r} is outside the supported port or unsigned 16-bit value range"
                )

        self.sync_answers = None
        self.random1 = random if random is not None else Jai1Random()
        self.request = request
        header, info = native.dialect_tables(dialect)
        starts, commands = starts_of(code)
        self._native = _core.player(
            {
                "generation": 1,
                "data": bytes(code.data),
                "dialect": header,
                "dialect_info": info,
                "start": self._start_position,
                "muted": native.muted_paths(self.muted),
                "ports": list(self.ports.items()),
                "sync_answers": None,
                "random": self.random1,
                "voices": self.voice_model,
                "no_instruments": type(self.voice_model) is NoInstruments,
                "voice_limit": voice_limit,
                "ends_reported": ends_reported,
                "subframe_seconds": clock1.SUBFRAME_SECONDS,
                "command_at": partial(native.command_at, code),
                "request": _asked(request),
                "starts": starts,
                "starts_commands": commands,
            }
        )
        self._native_state()

    def _clock_now(self) -> clock1.Jai1Clock:
        subframe, accumulator, free = _core.clock(self._native)
        clock = clock1.Jai1Clock()
        clock.subframe = subframe
        clock.accumulator = accumulator
        clock.free = free
        clock.time = clock.time_of(subframe)
        return clock

    def _tracks_now(self) -> tuple[list[JaiTrack], JaiTrack | None]:
        return tracks_of(_core.tracks(self._native), _make_track, _more)

    @property
    def jai1_tracks(self) -> list[Jai1Track]:
        return [track for track in self.tracks if isinstance(track, Jai1Track)]


def _asked(request: PortRequest | None) -> tuple[bytes, list[tuple[int, int]], tuple[int, int] | None] | None:
    if request is None:
        return None

    if type(request) is not PortRequest:
        raise TypeError(f"expected PortRequest for request, got {type(request).__name__!r}")

    if not all(type(index) is int and 0 <= index < 256 for index in request.path):
        raise ValueError(f"track path must contain byte-sized child indexes, got {request.path!r}")

    ports = list(request.ports.items())
    done = request.done
    if not all(map(native.ints, ports)) or not (done is None or (len(done) == 2 and native.ints(done))):
        raise TypeError("request port assignments and completion values must be integer pairs")

    return bytes(request.path), ports, done


def starts_of(code: Bytecode) -> tuple[bytes, bytes]:
    found = _starts.get(id(code))
    if found is not None and found[0]() is code:
        return found[1], found[2]

    starts = sorted(code.items)
    commands = bytes(isinstance(code.items[start], Command) for start in starts)
    made = (array("q", starts).tobytes(), commands)
    key = id(code)

    def forget(reference: "weakref.ref[Bytecode]") -> None:
        entry = _starts.get(key)
        if entry is not None and entry[0] is reference:
            del _starts[key]

    _starts[key] = (weakref.ref(code, forget), *made)
    return made


def _make_track(path: tuple[int, ...]) -> JaiTrack:
    return Jai1Track(path)


def _more(track: JaiTrack, item: dict[str, Any]) -> None:
    assert isinstance(track, Jai1Track)
    track.regs = list(item["registers"])
    track.timed = [TimedParam(*fields) for fields in item["timed"]]
    for name in (
        "flags",
        "tempo",
        "tempo_set",
        "accumulator",
        "tempo_factor",
        "time_relation",
        "pause_status",
        "final_transpose",
        "last_note",
        "note_flags",
        "gate_mode",
        "note_played",
        "note_ticks",
        "enabled",
        "raised",
        "active",
        "saved_position",
        "saved_wait",
        "child_mutes",
        "connection",
    ):
        setattr(track, name, item[name])

    for name in ("handlers", "routes", "pan_types", "parent_pan_types"):
        setattr(track, name, list(item[name]))

    track.oscillators = [TrackOscillator(*fields) for fields in item["oscillators"]]
    track.reported_oscillators = [
        None if fields is None else TrackOscillator(*fields) for fields in item["reported_oscillators"]
    ]


__all__ = ["TRACK_POOL", "Jai1Player", "PortRequest", "starts_of"]
