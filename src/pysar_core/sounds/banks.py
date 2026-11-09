"""Describe playable instrument banks independently of their storage format.

Programs contain key ranges and velocity ranges from 0 through 127. Instruments refer to entries in the bank's wave
collection. BankFiles carries serialized output and conversion warnings.
"""

import enum
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Protocol, TypeVar

from pysar_core.sequence.commands import FULL_VOLUME, MIDDLE_C, PAN_CENTER
from pysar_core.sequence.tracks import MAX_ENVELOPE
from pysar_core.sounds.oscillators import Oscillators
from pysar_core.sounds.waves import Waves

ALL_VALUES = range(128)
Area = tuple[range, range]
INTERPOLATION_POLYPHASE = 0
INTERPOLATION_LINEAR = 1
INTERPOLATION_NONE = 2
DEFAULT_ORIGINAL_KEY = MIDDLE_C


@dataclass(frozen=True, slots=True)
class Instrument:
    wave: int
    attack: int = MAX_ENVELOPE
    hold: int = 0
    decay: int = MAX_ENVELOPE
    sustain: int = MAX_ENVELOPE
    release: int = MAX_ENVELOPE
    original_key: int = DEFAULT_ORIGINAL_KEY
    tune: float = 1.0
    volume: int = FULL_VOLUME
    pan: int = PAN_CENTER
    surround_pan: int = 0
    ignores_note_off: bool = False
    alternate_assign: int = 0
    interpolation: int = INTERPOLATION_POLYPHASE
    oscillators: Oscillators | None = None


@dataclass(frozen=True, slots=True)
class VelocityRegion:
    velocities: range
    instrument: Instrument


@dataclass(frozen=True, slots=True)
class KeyRegion:
    keys: range
    velocities: tuple[VelocityRegion, ...]


Program = tuple[KeyRegion, ...]


class ProgramKind(enum.Enum):
    SINGLE = "single"
    PSG = "psg"
    NOISE = "noise"
    DIRECT_PCM = "direct pcm"
    NULL = "null"
    DRUM_SET = "drum set"
    KEY_SPLIT = "key split"
    KEY_REGIONS = "key regions"
    VELOCITY_SPLIT = "velocity split"


@dataclass(frozen=True, slots=True)
class Zone:
    program: int
    keys: range
    velocities: range
    instrument: Instrument


def zones_of(program: Program | None, number: int = 0) -> list[Zone]:
    return [
        Zone(number, key_region.keys, region.velocities, region.instrument)
        for key_region in program or ()
        for region in key_region.velocities
    ]


def overlap(first: range, second: range) -> range:
    return range(max(first.start, second.start), min(first.stop, second.stop))


class Layer(Protocol):
    keys: range
    velocities: range


AnyLayer = TypeVar("AnyLayer", bound=Layer)
Part = TypeVar("Part")


def layered_program(
    layers: Sequence[AnyLayer], instrument_of: Callable[[list[AnyLayer]], Instrument | None]
) -> Program | None:
    parts = []
    for keys in _parts(layer.keys for layer in layers):
        playing = [layer for layer in layers if _covers(layer.keys, keys)]
        parts.append((keys, _velocity_regions(playing, instrument_of)))

    program = tuple(KeyRegion(keys, velocities) for keys, velocities in _merged(parts) if velocities)
    return program or None


def _velocity_regions(
    layers: list[AnyLayer], instrument_of: Callable[[list[AnyLayer]], Instrument | None]
) -> tuple[VelocityRegion, ...]:
    parts = []
    for part in _parts(layer.velocities for layer in layers):
        playing = [layer for layer in layers if _covers(layer.velocities, part)]
        parts.append((part, instrument_of(playing)))

    return tuple(
        VelocityRegion(velocities, instrument) for velocities, instrument in _merged(parts) if instrument is not None
    )


def _parts(ranges: Iterable[range]) -> list[range]:
    bounds = {ALL_VALUES.start, ALL_VALUES.stop}
    for values in ranges:
        bounds |= {values.start, values.stop}

    return [range(first, stop) for first, stop in pairwise(sorted(bounds))]


def _merged(parts: list[tuple[range, Part]]) -> list[tuple[range, Part]]:
    merged: list[tuple[range, Part]] = []
    for values, part in parts:
        if merged and merged[-1][1] == part:
            merged[-1] = (range(merged[-1][0].start, values.stop), part)
        else:
            merged.append((values, part))

    return merged


def _covers(values: range, part: range) -> bool:
    return values.start <= part.start and part.stop <= values.stop


@dataclass(slots=True)
class Bank:
    programs: list[Program | None]
    waves: Waves
    kinds: list[ProgramKind | None] = field(default_factory=list)

    def kind(self, program: int) -> ProgramKind | None:
        return self.kinds[program] if 0 <= program < len(self.kinds) else None

    def find(self, program: int, key: int, velocity: int) -> Instrument | None:
        regions = self.programs[program] if 0 <= program < len(self.programs) else None
        for key_region in regions or ():
            if key not in key_region.keys:
                continue

            for velocity_region in key_region.velocities:
                if velocity in velocity_region.velocities:
                    return velocity_region.instrument

            return None

        return None

    def zones(self) -> list[Zone]:
        return [zone for number, program in enumerate(self.programs) for zone in zones_of(program, number)]


@dataclass(slots=True)
class BankFiles:
    bank: bytes
    waves: bytes
    warnings: list[str] = field(default_factory=list)
    close: bool = True
