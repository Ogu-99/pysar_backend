"""Approximate track envelopes between SEQ and JaiSeq.

Scores store SEQ envelope controls. seq_envelope() chooses controls nearest to a JaiSeq envelope's timing and sustain.
jai_envelope() converts those controls back to simple_adsr values. Different curve shapes prevent exact conversion.
"""

import math
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache, partial

from pysar_core.sounds import envelope
from pysar_core.sounds.oscillators import DIRECT_RELEASE_CURVE_SHIFT, DIRECT_RELEASE_TICKS, LEVEL_ONE, TICKS_PER_SECOND

FULL_SUSTAIN = 0x7FFF
MAX_TICKS = 0x7FFF
EXPONENTIAL_RELEASE = 3 << DIRECT_RELEASE_CURVE_SHIFT


@dataclass(frozen=True, slots=True)
class NoteEnvelope:
    """Store SEQ envelope overrides from 0 to 127. None inherits the instrument's corresponding part."""

    attack: int | None = None
    hold: int | None = None
    decay: int | None = None
    sustain: int | None = None
    release: int | None = None

    @property
    def complete(self) -> bool:
        parts = (self.attack, self.hold, self.decay, self.sustain, self.release)
        return all(part is not None for part in parts)


@dataclass(frozen=True, slots=True)
class JaiEnvelope:
    """Store the operands of JaiSeq's simple_adsr command.

    Envelope times use 600 Hz ticks. Sustain uses a scale of 0x8000. Release packs its curve in the top two bits
    and its duration in the remaining bits. Zero release leaves the voice sounding.
    """

    attack: int
    hold: int
    decay: int
    sustain: int
    release: int


def seq_envelope(
    attack: int | None, hold: int | None, decay: int | None, sustain: int | None, release: int | None
) -> NoteEnvelope:
    """Approximate JaiSeq envelope operands with SEQ controls. None retains instrument inheritance."""
    level = None if sustain is None else max(sustain, 0) / LEVEL_ONE
    settled = envelope.FULL_LEVEL if level is None else _level_steps(level)
    seq_sustain = None if level is None else _closest_sustain(level)
    seq_decay = None
    if decay is not None:
        seq_decay = _closest_fall(envelope.FULL_LEVEL, settled, _seconds(decay))

    seq_release = None
    if release is not None:
        # SEQ has no release-curve selector. Match duration and keep its native curve.
        seconds = _seconds(release & DIRECT_RELEASE_TICKS)
        seq_release = _closest_fall(settled, envelope.SILENCE, seconds)

    return NoteEnvelope(
        attack=None if attack is None else _closest_attack(_seconds(attack)),
        hold=None if hold is None else _closest_hold(_seconds(hold)),
        decay=seq_decay,
        sustain=seq_sustain,
        release=seq_release,
    )


def jai_envelope(parts: NoteEnvelope, own: NoteEnvelope) -> JaiEnvelope:
    """Approximate SEQ controls with JaiSeq simple_adsr operands.

    Args:
        own: Instrument defaults for unspecified parts. Missing defaults use SEQ's maximum control value.
    """

    def part(name: str) -> int:
        value: int | None = getattr(parts, name)
        if value is None:
            value = getattr(own, name)

        return envelope.MAX_VALUE if value is None else value

    sustain = part("sustain")
    level = envelope.sustain_level(sustain)
    amplitude = 10 ** (level / 200) if sustain else 0.0
    decay = envelope.fall_milliseconds(envelope.FULL_LEVEL, level, part("decay"))
    release = envelope.fall_milliseconds(level, envelope.SILENCE, part("release"))
    return JaiEnvelope(
        attack=_ticks(envelope.attack_milliseconds(part("attack"))),
        hold=_ticks(envelope.hold_milliseconds(part("hold"))),
        decay=_ticks(decay),
        sustain=min(round(amplitude * LEVEL_ONE), FULL_SUSTAIN),
        release=EXPONENTIAL_RELEASE | (min(_ticks(release), DIRECT_RELEASE_TICKS) or 1),
    )


def _ticks(milliseconds: float) -> int:
    if not math.isfinite(milliseconds):
        return MAX_TICKS

    ticks = round(milliseconds * TICKS_PER_SECOND / envelope.MILLISECONDS_PER_SECOND)
    return min(max(ticks, 0), MAX_TICKS)


def _seconds(ticks: int) -> float:
    return max(ticks, 0) / TICKS_PER_SECOND


def _level_steps(level: float) -> int:
    if level <= 0:
        return envelope.SILENCE

    return max(round(200 * math.log10(level)), envelope.SILENCE)


@lru_cache(maxsize=256)
def _closest_attack(seconds: float) -> int:
    return _closest(envelope.attack_milliseconds, seconds * 1000)


@lru_cache(maxsize=256)
def _closest_hold(seconds: float) -> int:
    return _closest(envelope.hold_milliseconds, seconds * 1000)


@lru_cache(maxsize=256)
def _closest_sustain(level: float) -> int:
    return _closest(envelope.sustain_level, _level_steps(level))


@lru_cache(maxsize=1024)
def _closest_fall(start: int, end: int, seconds: float) -> int:
    if start <= end:
        return envelope.MAX_VALUE

    falls = partial(envelope.fall_milliseconds, start, end)
    return _closest(falls, seconds * 1000)


def _closest(measure: Callable[[int], float], target: float) -> int:
    values = range(envelope.MAX_VALUE + 1)
    return min(values, key=lambda value: abs(measure(value) - target))
