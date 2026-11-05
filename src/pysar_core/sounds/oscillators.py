"""Estimate oscillator timing and approximate it with envelope settings.

Sound adapters use close_envelope() when converting JAudio instruments to
formats with attack, hold, decay, sustain and release settings. Renderers use
the table timing and effect calculations to estimate how long notes sound.
"""

import math
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache, partial

from pysar_core.sounds import envelope

TARGET_VOLUME = 0
TARGET_PITCH = 1
TARGET_PAN = 2
TARGET_FX_MIX = 3
TARGET_DOLBY = 4
TARGET_VIBRATO = 5
TARGET_TREMOLO = 6
FIRST_END_MODE = 0x0B
MODE_LOOP = 0x0D
MODE_HOLD = 0x0E
MODE_STOP = 0x0F
LEVEL_ONE = 32768
TICKS_PER_SECOND = 600
DIRECT_RELEASE_CURVE_SHIFT = 14
DIRECT_RELEASE_TICKS = 0x3FFF
SENSE_NONE = 0
SENSE_VELOCITY = 1
SENSE_KEY = 2
SENSE_SPANS = (0, 127)
SENSE_TOP = 127

Point = tuple[int, int, int]
Table = tuple[Point, ...]


@dataclass(frozen=True, slots=True)
class Oscillator:
    target: int
    rate: float
    attack: Table | None
    release: Table | None
    scale: float = 1.0
    vertex: float = 0.0
    release_continues: bool = False


@dataclass(frozen=True, slots=True)
class RandomEffect:
    target: int
    base: float
    range: float


@dataclass(frozen=True, slots=True)
class SenseEffect:
    target: int
    sense: int
    max_point: int
    start_level: float
    end_level: float


Effect = RandomEffect | SenseEffect


@dataclass(frozen=True, slots=True)
class Oscillators:
    slots: tuple[Oscillator, ...]
    volume: float = 1.0
    pan: float = 0.5
    direct_release: int = 0
    effects: tuple[Effect, ...] = ()


#
# How long tables take
#


@dataclass(frozen=True, slots=True)
class Course:
    peak: float
    peak_level: float
    held: float
    settled: float
    level: float
    end: int


NEAR_PEAK = 0.95


@lru_cache(maxsize=1024)
def course_of(table: Table | None) -> Course:
    if table is None:
        return Course(0.0, 1.0, math.inf, 0.0, 1.0, MODE_HOLD)

    reached: list[tuple[float, float]] = []
    time = 0.0
    end = MODE_HOLD
    for mode, ticks, value in table:
        if mode >= FIRST_END_MODE:
            end = mode
            break

        time += max(ticks, 0)
        reached.append((time, value / LEVEL_ONE))

    if not reached:
        return Course(0.0, 0.0, 0.0, 0.0, 0.0, end)

    highest = max(level for _, level in reached)
    threshold = highest - (1 - NEAR_PEAK) * abs(highest)
    near = [level >= threshold for _, level in reached]
    first = near.index(True)
    last = first
    while last + 1 < len(reached) and near[last + 1]:
        last += 1

    peak, level = reached[first][0], reached[-1][1]
    held = reached[last][0] - peak
    if end in (MODE_HOLD, MODE_LOOP) and last == len(reached) - 1:
        held = math.inf

    return Course(peak, highest, held, time, level, end)


def table_seconds(ticks: float, rate: float) -> float:
    return ticks / (TICKS_PER_SECOND * rate) if rate > 0 else math.inf


def release_seconds(oscillator: Oscillator, direct_release: int = 0) -> float:
    if direct_release:
        ticks = direct_release & DIRECT_RELEASE_TICKS
        return table_seconds(ticks, oscillator.rate)

    if oscillator.release is None:
        return 0.0

    if oscillator.release_continues:
        return 0.0

    return table_seconds(course_of(oscillator.release).settled, oscillator.rate)


def stops_after(oscillator: Oscillator) -> float | None:
    course = course_of(oscillator.attack)
    if course.end != MODE_STOP:
        return None

    return table_seconds(course.settled, oscillator.rate)


def settle_seconds(oscillator: Oscillator) -> float:
    table = oscillator.attack
    course = course_of(table)
    ticks = course.settled
    if table is not None and course.end == MODE_HOLD:
        ticks = _steady_from(table)

    return table_seconds(ticks, oscillator.rate)


@lru_cache(maxsize=1024)
def _steady_from(table: Table) -> float:
    reached: list[tuple[float, int]] = []
    time = 0.0
    for mode, ticks, value in table:
        if mode >= FIRST_END_MODE:
            break

        time += max(ticks, 0)
        reached.append((time, value))

    steady = time
    for when, value in reversed(reached):
        if value != reached[-1][1]:
            break

        steady = when

    return steady


#
# The closest envelope of the SDK's kind
#


@dataclass(frozen=True, slots=True)
class CloseEnvelope:
    attack: int
    hold: int
    decay: int
    sustain: int
    release: int
    exact: bool


def close_envelope(oscillator: Oscillator, direct_release: int = 0) -> CloseEnvelope:
    course = course_of(oscillator.attack)
    rate = oscillator.rate
    level = 0.0 if course.end == MODE_STOP else course.level
    sustain = _closest_sustain(level * oscillator.scale + oscillator.vertex)
    attack = _closest_attack(table_seconds(course.peak, rate))
    release = _release(oscillator, direct_release, sustain)
    exact = _exact(course)
    if not math.isfinite(course.held):
        return CloseEnvelope(attack, 0, envelope.MAX_VALUE, sustain, release, exact)

    held = table_seconds(course.held, rate)
    falling = table_seconds(course.settled - course.peak - course.held, rate)
    top, settled = envelope.FULL_LEVEL, envelope.sustain_level(sustain)
    decay = _closest_fall(top, settled, falling)
    return CloseEnvelope(attack, _closest_hold(held), decay, sustain, release, exact)


def _exact(course: Course) -> bool:
    return course.end == MODE_HOLD and course.peak_level >= 1.0 - 1 / LEVEL_ONE


def _release(oscillator: Oscillator, direct_release: int, sustain: int) -> int:
    seconds = release_seconds(oscillator, direct_release)
    return _closest_fall(envelope.sustain_level(sustain), envelope.SILENCE, seconds)


@lru_cache(maxsize=256)
def _closest_attack(seconds: float) -> int:
    return _closest(envelope.attack_milliseconds, _milliseconds(seconds))


@lru_cache(maxsize=256)
def _closest_hold(seconds: float) -> int:
    return _closest(envelope.hold_milliseconds, _milliseconds(seconds))


@lru_cache(maxsize=256)
def _closest_sustain(level: float) -> int:
    steps = 200 * math.log10(level) if level > 0 else envelope.SILENCE
    return _closest(envelope.sustain_level, steps)


@lru_cache(maxsize=1024)
def _closest_fall(start: int, end: int, seconds: float) -> int:
    if start <= end:
        return envelope.MAX_VALUE

    falls = partial(envelope.fall_milliseconds, start, end)
    return _closest(falls, _milliseconds(seconds))


def _closest(measure: Callable[[int], float], target: float) -> int:
    values = range(envelope.MAX_VALUE + 1)
    return min(values, key=lambda value: abs(measure(value) - target))


def _milliseconds(seconds: float) -> float:
    return seconds * envelope.MILLISECONDS_PER_SECOND


#
# What other formats leave out
#

TABLE_ENVELOPES = (
    "JAudio2's envelopes are tables, which become the closest envelopes of an"
    " attack, hold, decay, sustain and release"
)
INEXACT_TABLES = (
    "These programs' tables loop, stop by themselves or stay below full volume,"
    " which those envelopes only come near"
)
OTHER_OSCILLATORS = (
    "These programs' oscillators of the pitch, the pan or the vibrato are left out"
)
EFFECTS_LEFT_OUT = (
    "These programs change the volume, pitch or pan of their notes at random or"
    " by key and velocity as they start, which is left out"
)


def left_out(oscillators: Oscillators) -> list[str]:
    found = []
    attack = oscillators.slots[0].attack if oscillators.slots else None
    volume = bool(oscillators.slots) and oscillators.slots[0].target == TARGET_VOLUME
    if volume and attack is not None and not _exact(course_of(attack)):
        found.append(INEXACT_TABLES)

    if any(each.target != TARGET_VOLUME for each in oscillators.slots):
        found.append(OTHER_OSCILLATORS)

    if oscillators.effects:
        found.append("These programs change the volume, pitch or pan of their notes at random or"
    " by key and velocity as they start, which is left out")

    return found


#
# Effects
#


def sense_level(effect: SenseEffect, key: int, velocity: int) -> float:
    if effect.sense == SENSE_VELOCITY:
        point = velocity
    elif effect.sense == SENSE_KEY:
        point = key
    else:
        point = 0

    start, end, top = effect.start_level, effect.end_level, effect.max_point
    if top in SENSE_SPANS:
        return start + point * (end - start) / SENSE_TOP

    if point < top:
        return start + (1.0 - start) * (point / top)

    return (end - 1.0) * ((point - top) / (SENSE_TOP - top)) + 1.0
