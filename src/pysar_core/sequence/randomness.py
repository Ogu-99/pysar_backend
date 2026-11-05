"""Reproduce SEQ random choices and record their use.

GameRandom matches the SDK generator. Drawing records the choices a sequence makes and can replace selected draws for
variation playback. Recorded draw numbers follow execution order rather than command positions.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from pysar_core.sequence.variables import s32

# Match the SDK seed so untouched playback makes the same random choices as a fresh game.
RANDOM_SEED = 0x12345678
RANDOM_MULTIPLIER = 1664525
RANDOM_INCREMENT = 1013904223
RANDOM_BITS = 16


class RandomSource(Protocol):
    """Supply unsigned 16-bit draws for sequence playback."""

    def next(self) -> int:
        """Draw the next integer in the inclusive range 0..65535."""
        ...


class GameRandom:
    def __init__(self, seed: int = RANDOM_SEED) -> None:
        self.state = seed

    def next(self) -> int:
        self.state = (self.state * RANDOM_MULTIPLIER + RANDOM_INCREMENT) & 0xFFFFFFFF
        return self.state >> RANDOM_BITS


@dataclass(frozen=True, slots=True)
class Draw:
    number: int
    track: int
    minimum: int
    maximum: int
    value: int


class Drawing:
    def __init__(self, source: RandomSource, choices: Mapping[int, int] | None = None, *, record: bool = False) -> None:
        self.source = source
        self.choices = dict(choices or {})
        self.record = record
        self.draws: list[Draw] = []
        self.count = 0

    def between(self, minimum: int, maximum: int, track: int) -> int:
        number = self.count
        self.count += 1
        product = s32(self.source.next() * (maximum - minimum + 1))
        value = s32((product >> RANDOM_BITS) + minimum)
        chosen = self.choices.get(number)
        if chosen is not None:
            low, high = sorted((minimum, maximum))
            value = min(max(chosen, low), high)

        if self.record:
            self.draws.append(Draw(number, track, minimum, maximum, value))

        return value
