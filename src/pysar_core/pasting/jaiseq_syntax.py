"""Emit JaiSeq commands for the selected engine generation.

Syntax translates score settings into JAudio1 or JAudio2 operands. The sequence writer uses it to share scheduling
logic across dialects. items_copied() clones command graphs while preserving targets outside the copied selection.
"""

import copy
import math
from collections.abc import Callable

from pysar_core.pasting.envelopes import JaiEnvelope
from pysar_core.pasting.jaiseq_lanes import GATE_SLOT
from pysar_core.pasting.scores import JAI_LFO_HERTZ, Setting
from pysar_core.sequence.commands import Command
from pysar_core.sequence.jaiseq.clock import SUBFRAME_SECONDS
from pysar_core.sequence.jaiseq.commands import (
    SWEEP,
    TIE,
    Condition,
    Instruction,
    Item,
    JumpTable,
    Note,
    NoteOff,
    Opcode,
    Operand,
    Wait,
)
from pysar_core.sequence.jaiseq.dialect import JaiDialect
from pysar_core.sequence.jaiseq.jaudio1.opcodes import Opcode1
from pysar_core.sequence.jaiseq.jaudio1.registers import PARAMETER_SCALE as JAUDIO1_SCALE
from pysar_core.sequence.jaiseq.jaudio1.tracks import FLAG_SHIFT, OWN_VALUES, Register1
from pysar_core.sequence.jaiseq.registers import Operation, SpecialRegister
from pysar_core.sequence.jaiseq.settings import (
    PARAMETER_SCALE,
    RATE_SCALE,
    TREMOLO_DEPTH_SCALE,
    VIBRATO_DEPTH_FINE_SCALE,
)
from pysar_core.sequence.jaiseq.tracks import Timed

# The default bend sense maps a full pitch parameter to four octaves.
SEMITONES_PER_PITCH = 48
MAX_PARAMETER = 0x7FFF
U16_MAX = 0xFFFF
U8_MAX = 0xFF
MAX_KEY = 0x7F
FULL_GATE = 100
LENGTH_SIZE_SHIFT = 3
MAX_LENGTH_BYTES = 3
JAUDIO1_TIE = 0x20
JAUDIO1_SWEEP = 0x40
OWN_VALUES_FLAG = OWN_VALUES << FLAG_SHIFT
JAUDIO1_BANK_PROGRAM = 6
ALWAYS = 0
JAUDIO1_PARENT_WEIGHT = 12
JAUDIO1_LOAD_U16 = 0xAC
JAUDIO1_PARAM_S16 = 0x9C
JAUDIO1_COMPARE_U8 = 0xA7
LFOS_LEFT_OUT = "vibrato and tremolo are omitted because JAudio1 tracks have no LFO controls"


def items_copied(items: list[Item]) -> dict[int, Item]:
    """Copy selected items and redirect references between them.

    The result is keyed by original object identity. References outside the selection keep their original targets.
    """
    copies_of: dict[int, Item] = {id(item): copy.copy(item) for item in items}

    def moved(operand: Operand) -> Operand:
        return copies_of.get(id(operand), operand)

    for item in copies_of.values():
        if isinstance(item, Instruction):
            item.operands = tuple(moved(operand) for operand in item.operands)
        elif isinstance(item, JumpTable):
            item.targets = [_command(moved(target)) for target in item.targets]

    return copies_of


def _command(item: object) -> Command:
    assert isinstance(item, Command)
    return item


class Syntax:
    """Create commands with the selected generation's operand layout and units."""

    def __init__(self, dialect: JaiDialect) -> None:
        self.dialect = dialect

        self.is_jaudio1 = dialect.generation == 1
        self.scale = JAUDIO1_SCALE if self.is_jaudio1 else PARAMETER_SCALE

    def wait(self, ticks: int) -> list[Item]:
        most = U16_MAX if self.is_jaudio1 else None
        waits: list[Item] = []
        while ticks > 0:
            step = ticks if most is None else min(ticks, most)
            waits.append(Wait(step))
            ticks -= step

        return waits

    def lane_head(self) -> list[Item]:
        return [Instruction(JAUDIO1_LOAD_U16, (JAUDIO1_PARENT_WEIGHT, MAX_PARAMETER))]

    def children_running(self) -> list[Item]:
        if self.is_jaudio1:
            return [Instruction(JAUDIO1_COMPARE_U8, (Register1.CHILDREN, 0))]

        operands = (Operation.COMPARE, SpecialRegister.CHILDREN, 0)
        return [Instruction(Opcode.REG_I, operands)]

    def jump_while(self, target: Command) -> Instruction:
        opcode = Opcode1.JMP_F if self.is_jaudio1 else Opcode.JMP_F
        return Instruction(opcode, (Condition.NOT_ZERO, target))

    def nop(self) -> Instruction:
        return Instruction(Opcode1.NOP if self.is_jaudio1 else Opcode.NOP)

    def call(self, target: Command) -> Instruction:
        opcode = Opcode1.CALL_F if self.is_jaudio1 else Opcode.CALL_F
        return Instruction(opcode, (ALWAYS, target))

    def return_always(self) -> Instruction:
        return Instruction(Opcode1.RET_F if self.is_jaudio1 else Opcode.RET_F, (ALWAYS,))

    def finish(self) -> Instruction:
        return Instruction(Opcode1.FINISH if self.is_jaudio1 else Opcode.FINISH)

    def jump(self, target: Command) -> Instruction:
        # Luigi's Mansion JMP uses a stale target address. Unconditional JMP_F avoids it.

        if self.is_jaudio1:
            return Instruction(Opcode1.JMP_F, (0, target))

        return Instruction(Opcode.JMP, (target,))

    def open_track(self, index: int, target: Command, *, own_values: bool = True) -> Instruction:
        if self.is_jaudio1:
            flags = OWN_VALUES_FLAG if own_values else 0
            return Instruction(Opcode1.OPEN_TRACK, (flags | index, target))

        return Instruction(Opcode.OPEN_TRACK, (index, target))

    def timebase(self, timebase: int) -> list[Item]:
        if self.is_jaudio1:
            return [Instruction(Opcode1.TIME_BASE, (timebase & U16_MAX,))]

        register = SpecialRegister.TIMEBASE
        return [Instruction(Opcode.REG_LOAD, (register, timebase & U16_MAX))]

    def tempo(self, tempo: int) -> Instruction:
        opcode = Opcode1.TEMPO if self.is_jaudio1 else Opcode.TEMPO
        return Instruction(opcode, (min(max(tempo, 0), U16_MAX),))

    def program(self, bank: int, program: int) -> Instruction:
        value = (bank & U8_MAX) << 8 | program & U8_MAX
        if self.is_jaudio1:
            operands = (JAUDIO1_BANK_PROGRAM, value)
            return Instruction(JAUDIO1_LOAD_U16, operands)

        return Instruction(Opcode.BANK_PRG, (value,))

    def adsr(self, envelope: JaiEnvelope) -> Instruction:
        values = (envelope.attack, envelope.hold, envelope.decay, envelope.sustain, envelope.release)
        opcode = Opcode1.SIMPLE_ADSR if self.is_jaudio1 else Opcode.SIMPLE_ADSR
        return Instruction(opcode, values)

    def voice_note(self, key: int, slot: int, velocity: int) -> Note:
        return Note(key=key, flags=slot, velocity=velocity, length=None)

    def note_off(self, slot: int) -> NoteOff:
        return NoteOff(voice=slot)

    def last_note(self, key: int) -> Instruction:
        opcode = Opcode1.SET_LAST_NOTE if self.is_jaudio1 else Opcode.SET_LAST_NOTE
        return Instruction(opcode, (key,))

    def gate_note(self, key: int, velocity: int, ticks: int, *, ties: bool, sweeps: bool) -> Note:
        if not self.is_jaudio1:
            flags = GATE_SLOT | (TIE if ties else 0) | (SWEEP if sweeps else 0)
            return Note(key=key, flags=flags, velocity=velocity, length=ticks)

        # A zero gate keeps a tied voice alive until the next note command.
        gate = 0 if ties else FULL_GATE
        size = max(1, math.ceil(ticks.bit_length() / 8))
        flags = GATE_SLOT | (JAUDIO1_TIE if ties else 0) | (JAUDIO1_SWEEP if sweeps else 0)
        flags |= min(size, MAX_LENGTH_BYTES) << LENGTH_SIZE_SHIFT
        length = min(ticks, (1 << 8 * MAX_LENGTH_BYTES) - 1)
        return Note(key=key, flags=flags, velocity=velocity, length=length, gate=gate)

    def settings(self, values: dict[Setting, float], changed: set[Setting], notes: list[str]) -> list[Item]:
        items: list[Item] = []
        for setting, timed in _PARAMETERS.items():
            if setting in changed:
                value = _PARAMETER_VALUES[setting](values[setting])
                if setting is Setting.VOLUME and not self.is_jaudio1:
                    # JAudio2 squares its volume parameter. JAudio1 uses linear amplitude.
                    value = math.sqrt(value)
                items.append(self._parameter(timed, value))

        lfo = {*_VIBRATO, *_TREMOLO} & changed
        if lfo and self.is_jaudio1:
            if values[Setting.VIBRATO_DEPTH] or values[Setting.TREMOLO_DEPTH]:
                notes.append(LFOS_LEFT_OUT)
        elif lfo:
            items += self._lfos(values)

        return items

    def _parameter(self, timed: Timed, value: float) -> Instruction:
        stored = round(value * self.scale)
        stored = min(max(stored, -MAX_PARAMETER - 1), MAX_PARAMETER) & U16_MAX
        if self.is_jaudio1:
            return Instruction(JAUDIO1_PARAM_S16, (int(timed), stored))

        return Instruction(Opcode.PARAM_I, (int(timed), stored))

    def _lfos(self, values: dict[Setting, float]) -> list[Item]:
        semitones = abs(values[Setting.VIBRATO_DEPTH])
        registers = {
            SpecialRegister.VIBRATO_DEPTH_FINE: semitones / 12 * VIBRATO_DEPTH_FINE_SCALE,
            SpecialRegister.VIBRATO_RATE: _rate(values[Setting.VIBRATO_RATE]),
            SpecialRegister.VIBRATO_DELAY: _subframes(values[Setting.VIBRATO_DELAY]),
            SpecialRegister.TREMOLO_DEPTH: values[Setting.TREMOLO_DEPTH] * TREMOLO_DEPTH_SCALE,
            SpecialRegister.TREMOLO_RATE: _rate(values[Setting.TREMOLO_RATE]),
            SpecialRegister.TREMOLO_DELAY: _subframes(values[Setting.TREMOLO_DELAY]),
        }
        return [
            Instruction(Opcode.REG_LOAD, (register, min(max(round(value), 0), U16_MAX)))
            for register, value in registers.items()
        ]


def _rate(hertz: float) -> float:
    return hertz / JAI_LFO_HERTZ * RATE_SCALE


def _subframes(seconds: float) -> float:
    return seconds / SUBFRAME_SECONDS


def _pan(pan: float) -> float:
    return 0.5 + min(max(pan, -1.0), 1.0) / 2


def _pitch(semitones: float) -> float:
    return semitones / SEMITONES_PER_PITCH


def _share(value: float) -> float:
    return min(max(value, 0.0), 1.0)


_PARAMETERS = {
    Setting.VOLUME: Timed.VOLUME,
    Setting.PITCH: Timed.PITCH,
    Setting.FX_SEND: Timed.FX_MIX,
    Setting.PAN: Timed.PAN,
    Setting.SURROUND: Timed.DOLBY,
}
_PARAMETER_VALUES: dict[Setting, Callable[[float], float]] = {
    Setting.VOLUME: _share,
    Setting.PITCH: _pitch,
    Setting.FX_SEND: _share,
    Setting.PAN: _pan,
    Setting.SURROUND: _share,
}
_VIBRATO = (Setting.VIBRATO_DEPTH, Setting.VIBRATO_RATE, Setting.VIBRATO_DELAY)
_TREMOLO = (Setting.TREMOLO_DEPTH, Setting.TREMOLO_RATE, Setting.TREMOLO_DELAY)
