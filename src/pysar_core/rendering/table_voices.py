import struct
from array import array
from typing import TYPE_CHECKING

from pysar_core.rendering import _engine
from pysar_core.sequence.events import NoteOn, OscillatorChange
from pysar_core.sequence.voices import VoiceInfo
from pysar_core.sounds import Instrument
from pysar_core.sounds.oscillators import (
    MODE_HOLD,
    TARGET_FX_MIX,
    TARGET_PAN,
    TARGET_PITCH,
    TARGET_VOLUME,
    Effect,
    Oscillator,
    Oscillators,
    RandomEffect,
    Table,
    release_seconds,
    sense_level,
    settle_seconds,
    stops_after,
)
from pysar_core.sounds.waves import WaveSummary

if TYPE_CHECKING:
    from pysar_core.rendering._engine import Engine

NO_TABLE = -1
FULL_LEVEL = 0x7FFF
SIGN_BIT = 0x8000
MIDDLE = 0.5
PAN_SCALE = 2.0
RANDOM_MULTIPLIER = 0x19660D
RANDOM_INCREMENT = 0x3C6EF35F
RANDOM_MASK = 0xFFFFFFFF
RANDOM_SHIFT = 9
RANDOM_ONE = 0x3F800000
# A random effect draws r = (2 x - RANDOM_SPAN) x range + base
RANDOM_SPAN = 0.9999999


class EffectRandom:
    def __init__(self, seed: int = 0) -> None:
        self.state = seed

    def draw(self) -> float:
        self.state = (self.state * RANDOM_MULTIPLIER + RANDOM_INCREMENT) & RANDOM_MASK
        bits = self.state >> RANDOM_SHIFT | RANDOM_ONE
        (value,) = struct.unpack("<f", struct.pack("<I", bits))
        fraction: float = value - 1.0
        return fraction


class TableNotes:
    def __init__(self) -> None:
        self.random = EffectRandom()
        self._tables: dict[tuple[bool, Table], int] = {}

    def parameters(self, instrument: Instrument, key: int, velocity: int) -> tuple[float, float, float]:
        shape = instrument.oscillators
        if shape is None:
            raise ValueError("The instrument has no oscillators.")

        values = [shape.volume, instrument.tune, shape.pan, 0.0]
        for effect in shape.effects:
            self._apply(effect, key, velocity, values)

        volume, pitch, pan, _ = values
        return volume, pitch, pan * PAN_SCALE - 1.0

    def start(
        self,
        engine: "Engine",
        voice: int,
        instrument: Instrument,
        note: NoteOn,
        *,
        own: bool = False,
    ) -> None:
        shape = instrument.oscillators if own else playing_shape(instrument, note)
        if shape is None:
            raise ValueError("The instrument has no oscillators.")

        oscillators = tuple(
            self._oscillator(engine, oscillator) for oscillator in shape.slots
        )
        _engine.set_oscillators(engine, voice, oscillators, shape.direct_release)

    def set_track_oscillator(
        self, engine: "Engine", track: int, change: OscillatorChange
    ) -> None:
        oscillator = Oscillator(
            change.target,
            change.rate,
            change.attack,
            change.release,
            change.width,
            change.vertex,
            release_continues=change.release_continues,
        )
        played = self._oscillator(engine, oscillator)
        _engine.set_track_oscillator(engine, track, change.slot, played)

    def _apply(
        self, effect: Effect, key: int, velocity: int, values: list[float]
    ) -> None:
        if isinstance(effect, RandomEffect):
            level = (
                2.0 * self.random.draw() - RANDOM_SPAN
            ) * effect.range + effect.base
        else:
            level = sense_level(effect, key, velocity)

        target = effect.target
        if target in (TARGET_VOLUME, TARGET_PITCH):
            values[target] *= level
        elif target == TARGET_PAN:
            values[target] += level - MIDDLE
        elif target == TARGET_FX_MIX:
            values[3] += level

    def _oscillator(
        self, engine: "Engine", oscillator: Oscillator
    ) -> tuple[int, float, int, int, float, float]:
        attack = self._table(engine, oscillator.attack, release=False)
        release = attack
        if not oscillator.release_continues:
            release = self._table(engine, oscillator.release, release=True)

        return (
            oscillator.target,
            oscillator.rate,
            attack,
            release,
            oscillator.scale,
            oscillator.vertex,
        )

    def _table(self, engine: "Engine", table: Table | None, *, release: bool) -> int:
        if table is None:
            return NO_TABLE

        key = (release, table)
        number = self._tables.get(key)
        if number is None:
            points = array("h", [value for point in table for value in point])
            number = _engine.add_table(engine, points)
            self._tables[key] = number

        return number


def playing_shape(instrument: Instrument, note: NoteOn) -> Oscillators:
    shape = instrument.oscillators
    if shape is None:
        raise ValueError("The instrument has no oscillators.")

    slots, direct_release = list(shape.slots), shape.direct_release
    parts = (note.attack, note.hold, note.decay, note.sustain)
    if None not in parts:
        # The game keeps the times and the level in 16 bits with a sign
        attack, hold, decay, sustain = (_signed(part or 0) for part in parts)
        table: Table = (
            (0, attack, FULL_LEVEL),
            (0, hold, FULL_LEVEL),
            (0, decay, sustain),
            (MODE_HOLD, 0, 0),
        )
        own = Oscillator(TARGET_VOLUME, 1.0, table, None)
        slots = [own, *slots[1:]] if slots else [own]
        direct_release = 0

    if note.release:
        direct_release = note.release

    return Oscillators(tuple(slots), shape.volume, shape.pan, direct_release)


def settle_of(instrument: Instrument, note: NoteOn) -> float:
    slots = playing_shape(instrument, note).slots
    return settle_seconds(slots[0]) if slots else 0.0


def voice_info(instrument: Instrument, note: NoteOn, wave: WaveSummary, pitch: float) -> VoiceInfo:
    duration = None
    if not wave.loops and pitch > 0:
        duration = wave.sample_count / (wave.sample_rate * pitch)

    shape = playing_shape(instrument, note)
    first = shape.slots[0] if shape.slots else None
    release = 0.0
    if first is not None:
        stops = stops_after(first)
        if stops is not None:
            duration = stops if duration is None else min(duration, stops)

        release = release_seconds(first, shape.direct_release)

    return VoiceInfo(duration=duration, release=release, peak_release=release)


def _signed(value: int) -> int:
    return (value + SIGN_BIT) % (2 * SIGN_BIT) - SIGN_BIT
