"""Translate Nintendo envelope settings into levels and timing.

Adapters and renderers use these calculations for envelope values from 0 through 127. Timing helpers return
milliseconds.
"""

import math

MAX_VALUE = 127
MILLISECONDS_PER_SECOND = 1000
SILENCE = -904
FULL_LEVEL = 0
ATTACK_DONE = -1 / 32
ATTACK_STEPS = 256
ATTACK_ROOT = 5
FIRST_TABLE_ATTACK = 109
FASTEST_ATTACK_STEPS = (0, 1, 5, 14, 26, 38, 51, 63, 73, 84, 92, 100, 109, 116, 123, 127, 132, 137, 143)

# NintendoWare rounds hold durations down to whole milliseconds.
HOLD_DIVISOR = 4
SUSTAIN_SCALE = 400
LOWEST_SUSTAIN_LEVELS = {0: -723, 1: -722}
IMMEDIATE_FALL = 65535.0
LINEAR_FALL_BELOW = 50


def _check(value: int) -> None:
    if not 0 <= value <= MAX_VALUE:
        raise ValueError(f"envelope value must be from 0 through {MAX_VALUE}, got {value!r}")


def attack_factor(attack: int) -> float:
    _check(attack)
    if attack < FIRST_TABLE_ATTACK:
        steps = ATTACK_STEPS - 1 - attack
    else:
        steps = FASTEST_ATTACK_STEPS[MAX_VALUE - attack]

    factor: float = (steps / ATTACK_STEPS) ** (1 / ATTACK_ROOT)
    return factor


def attack_milliseconds(attack: int) -> float:
    factor = attack_factor(attack)
    if factor == 0:
        return 0.0

    return math.log(ATTACK_DONE / SILENCE) / math.log(factor)


def hold_milliseconds(hold: int) -> int:
    _check(hold)
    steps = hold + 1
    return steps * steps // HOLD_DIVISOR


def fall_rate(value: int) -> float:
    _check(value)
    if value == MAX_VALUE:
        return IMMEDIATE_FALL

    if value == MAX_VALUE - 1:
        return 120 / 5

    if value < LINEAR_FALL_BELOW:
        return (2 * value + 1) / 128 / 5

    return 60 / (MAX_VALUE - 1 - value) / 5


def fall_milliseconds(start: int, end: int, value: int) -> float:
    return (start - end) / fall_rate(value)


def settle_milliseconds(attack: int, hold: int, decay: int, sustain: int) -> float:
    level = sustain_level(sustain)
    if level >= FULL_LEVEL:
        return attack_milliseconds(attack)

    decay_time = fall_milliseconds(FULL_LEVEL, level, decay)
    return attack_milliseconds(attack) + hold_milliseconds(hold) + decay_time


def sustain_level(sustain: int) -> int:
    _check(sustain)
    level = LOWEST_SUSTAIN_LEVELS.get(sustain)
    if level is not None:
        return level

    return math.floor(SUSTAIN_SCALE * math.log10(sustain / MAX_VALUE) + 0.5)
