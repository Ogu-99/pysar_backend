"""Resolve bank notes and load their waves for rendering.

Banks maps sequence bank and program numbers to playable notes. Wave metadata supports duration estimates before sample
decoding or native voice creation.
"""

from collections.abc import Callable, Collection, Sequence

from pysar_core.codec.audio import Audio
from pysar_core.errors import RenderError
from pysar_core.rendering import table_voices
from pysar_core.sequence.events import NoteOn
from pysar_core.sequence.voices import VoiceInfo
from pysar_core.sounds import Bank, Instrument, WaveSummary, Zone, envelope

SEMITONES_PER_OCTAVE = 12


class Instruments:
    def __init__(self, bank: Bank) -> None:
        self.bank = bank

    def find(self, program: int, key: int, velocity: int) -> Instrument | None:
        return self.bank.find(program, key, velocity)

    def zones(self) -> list[Zone]:
        return self.bank.zones()

    def wave(self, index: int) -> Audio:
        return self.bank.waves.audio(index)

    def summary(self, index: int) -> WaveSummary:
        return self.bank.waves.summary(index)

    def load(self) -> None:
        for wave in {zone.instrument.wave for zone in self.zones()}:
            self.bank.waves.summary(wave)

    def voice_info(self, note: NoteOn) -> VoiceInfo | None:
        key = played_key(note)
        instrument = self.find(note.program, key, note.velocity)
        if instrument is None:
            return None

        wave = self.bank.waves.summary(instrument.wave)
        if not wave.channel_count:
            return None

        # Duration estimates divide by this rate before the native engine can validate it.
        if wave.sample_rate <= 0:
            raise RenderError(f"wave {instrument.wave!r} sample rate must be positive, got {wave.sample_rate!r}")

        pitch = note_pitch(instrument, key)
        if instrument.oscillators is not None:
            return table_voices.voice_info(instrument, note, wave, pitch)

        duration = None
        if not wave.loops and pitch > 0:
            duration = wave.sample_count / (wave.sample_rate * pitch)

        attack, hold, decay, sustain, release = note_envelope(note, instrument)
        fall = envelope.fall_milliseconds
        top, silence = envelope.FULL_LEVEL, envelope.SILENCE
        level = envelope.sustain_level(sustain)
        decay_start = envelope.attack_milliseconds(attack)
        decay_start += envelope.hold_milliseconds(hold)
        decay_end = decay_start + fall(top, level, decay)
        return VoiceInfo(
            duration=duration,
            release=_seconds(fall(level, silence, release)),
            peak_release=_seconds(fall(top, silence, release)),
            decay=(_seconds(decay_start), _seconds(decay_end)),
            alternate_assign=instrument.alternate_assign,
            ignores_note_off=instrument.ignores_note_off,
        )


class Banks:
    def __init__(self, banks: Sequence[Instruments | None], envelope_seconds: float = 1.0) -> None:
        self.banks = list(banks)
        self.envelope_seconds = envelope_seconds

    def bank(self, number: int) -> Instruments | None:
        return self.banks[number] if 0 <= number < len(self.banks) else None

    def load(self) -> None:
        for bank in self.banks:
            if bank is not None:
                bank.load()

    def voice_info(self, note: NoteOn) -> VoiceInfo | None:
        bank = self.bank(note.bank)
        info = None if bank is None else bank.voice_info(note)
        scale = self.envelope_seconds
        if info is None or scale == 1.0:
            return info

        start, end = info.decay
        return VoiceInfo(
            info.duration,
            info.release * scale,
            info.peak_release * scale,
            (start * scale, end * scale),
            info.alternate_assign,
            info.ignores_note_off,
        )


class NumberedBanks(Banks):
    def __init__(self, numbers: Collection[int], read: Callable[[int], Instruments]) -> None:
        super().__init__([])
        self.numbers = frozenset(numbers)
        self._read = read
        self._read_banks: dict[int, Instruments] = {}

    def bank(self, number: int) -> Instruments | None:
        if number not in self.numbers:
            return None

        found = self._read_banks.get(number)
        if found is None:
            found = self._read(number)
            self._read_banks[number] = found

        return found

    def load(self) -> None:
        for number in sorted(self.numbers):
            bank = self.bank(number)
            assert bank is not None
            bank.load()


def note_envelope(note: NoteOn, instrument: Instrument) -> tuple[int, int, int, int, int]:
    return (
        instrument.attack if note.attack is None else note.attack,
        instrument.hold if note.hold is None else note.hold,
        instrument.decay if note.decay is None else note.decay,
        instrument.sustain if note.sustain is None else note.sustain,
        instrument.release if note.release is None else note.release,
    )


def played_key(note: NoteOn) -> int:
    sweep = note.sweep
    if sweep is None or not sweep.in_subframes:
        return note.key

    return note.key + round(sweep.semitones)


def note_pitch(instrument: Instrument, key: int) -> float:
    semitones = key - instrument.original_key
    return 2 ** (semitones / SEMITONES_PER_OCTAVE) * instrument.tune


def _seconds(milliseconds: float) -> float:
    return milliseconds / envelope.MILLISECONDS_PER_SECOND
