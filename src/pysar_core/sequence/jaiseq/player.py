"""Run JAudio2 sequences through the native interpreter.

JaiPlayer accepts a decoded sequence or a Bytecode wrapper and exposes the shared sequence playback interface.
Game input arrives through ports and sync_cpu replies. JAudio1 playback belongs to jaudio1.player.
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from functools import partial

from pysar_core.sequence.commands import Command
from pysar_core.sequence.jaiseq import _core, native
from pysar_core.sequence.jaiseq import clock as jai_clock
from pysar_core.sequence.jaiseq.bytecode import Sequence, known_layout, layout
from pysar_core.sequence.jaiseq.commands import Item
from pysar_core.sequence.jaiseq.dialect import JAUDIO2
from pysar_core.sequence.jaiseq.registers import U16, JaiRandom
from pysar_core.sequence.jaiseq.rhythm import CHORD_TRACK, looks_rhythmic
from pysar_core.sequence.jaiseq.stored import Found
from pysar_core.sequence.jaiseq.tracks import PORTS
from pysar_core.sequence.voices import NoInstruments, VoiceModel

DSP_VOICES = 64
TRACK_POOL = 200

_HANDLED = frozenset(
    {0xB1, 0xB2, 0xB3, 0xB4, 0xB8, 0xB9, 0xBA, 0xBB, *range(0xC1, 0xCD)}
    | {*range(0xD0, 0xDD), 0xE0, 0xE1, 0xE2, 0xE3, *range(0xE7, 0xEE), 0xF1}
    | {*range(0xF3, 0xFA), 0xFF}
)


@dataclass(eq=False)
class Bytecode:
    sequence: Sequence
    data: bytes = field(init=False)
    labels: dict[str, int] = field(init=False)
    offsets: dict[Item, int] = field(init=False)
    items: dict[int, Item] = field(init=False)
    positions: dict[Item, int] = field(init=False)
    decoded: dict[int, Found | None] = field(init=False, default_factory=dict)

    def __post_init__(self) -> None:
        laid_out = known_layout(self.sequence) or layout(self.sequence)
        self.data, self.labels, offsets = laid_out
        self.offsets = dict(zip(self.sequence.commands, offsets, strict=True))
        self.items = dict(zip(offsets, self.sequence.commands, strict=True))
        self.positions = self.sequence.positions()

    def start_of(self, start: str | Command) -> int:
        if isinstance(start, str):
            offset = self.labels.get(start)
            if offset is None:
                raise ValueError(f"sequence has no label {start!r}")

            return offset

        offset = self.offsets.get(start)
        if offset is None:
            raise ValueError("entry-point command is absent from the sequence")

        return offset


class JaiPlayer(native.NativePlayer):
    def __init__(
        self,
        sequence: Sequence | Bytecode,
        start: str | Command,
        *,
        muted: Collection[int] | None = None,
        ports: Mapping[int, int] | None = None,
        sync_answers: Mapping[int, int] | None = None,
        random: JaiRandom | None = None,
        voices: VoiceModel | None = None,
        voice_limit: int = DSP_VOICES,
        ends_reported: bool = False,
    ) -> None:
        if voice_limit <= 0:
            raise ValueError(f"voice_limit must be positive, got {voice_limit!r}")

        native.setup()
        code = sequence if isinstance(sequence, Bytecode) else Bytecode(sequence)
        dialect = code.sequence.dialect
        if dialect.generation != 2:
            raise ValueError(f"expected a JAudio2 sequence for JaiPlayer, got generation {dialect.generation!r}")

        if dialect.reader is not None or not native.same_operands(dialect, JAUDIO2, _HANDLED):
            raise ValueError(f"dialect {dialect.name!r} has operand layouts unsupported by JaiPlayer")

        if random is not None and type(random) is not JaiRandom:
            raise TypeError(f"expected JaiRandom for random, got {type(random).__name__!r}")

        self.voice_model = voices if voices is not None else NoInstruments()
        self.ends_reported = ends_reported
        self.code = code
        self._start_position = code.start_of(start)
        if muted is None:
            rhythmic = looks_rhythmic(code.sequence, start, code.positions)
            muted = (CHORD_TRACK,) if rhythmic else ()

        self.muted = frozenset(muted)
        self.ports = dict(ports or {})
        for port, value in self.ports.items():
            if not 0 <= port < PORTS or not 0 <= value <= U16:
                raise ValueError(
                    f"port assignment {port!r}: {value!r} is outside the supported port or unsigned 16-bit value range"
                )

        self.sync_answers = None if sync_answers is None else dict(sync_answers)
        answers = self.sync_answers
        if answers is not None and not all(map(native.ints, answers.items())):
            raise TypeError("sync_cpu queries and replies must be integers")

        self.random = random if random is not None else JaiRandom()
        header, info = native.dialect_tables(dialect)
        self._native = _core.player(
            {
                "generation": 2,
                "data": bytes(code.data),
                "dialect": header,
                "dialect_info": info,
                "start": self._start_position,
                "muted": native.muted_paths(self.muted),
                "ports": list(self.ports.items()),
                "sync_answers": None if answers is None else list(answers.items()),
                "random": self.random,
                "voices": self.voice_model,
                "no_instruments": type(self.voice_model) is NoInstruments,
                "voice_limit": voice_limit,
                "ends_reported": ends_reported,
                "subframe_seconds": jai_clock.SUBFRAME_SECONDS,
                "command_at": partial(native.command_at, code),
            }
        )
        self._native_state()

    def sync_cpu(self, value: int) -> int:
        answers = self.sync_answers
        if answers is None:
            return NO_SYNC

        return answers.get(value, 0)


# Games without a sync_cpu callback return this value.
NO_SYNC = 0xFFFF

__all__ = ["DSP_VOICES", "NO_SYNC", "TRACK_POOL", "Bytecode", "JaiPlayer"]
