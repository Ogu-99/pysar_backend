from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from pysar_core.sequence.variables import s32

# The game's random generator is linear congruential
# and starts with this state when the game starts.
RANDOM_SEED = 0x12345678
RANDOM_MULTIPLIER = 1664525
RANDOM_INCREMENT = 1013904223
RANDOM_BITS = 16


class RandomSource(Protocol):
    """Where random values come from"""

    def next(self) -> int:
        """Return the next random value from 0 to 0xFFFF"""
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
    def __init__(
        self,
        source: RandomSource,
        choices: Mapping[int, int] | None = None,
        *,
        record: bool = False,
    ) -> None:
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
