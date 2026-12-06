"""Convert MIDI channel events to game sequence commands.

from_midi() handles SEQ dialects and delegates JaiSeq to midi.jaiseq.
Unsupported MIDI controllers are omitted. Loop markers become sequence jumps.
"""

import math
from collections import defaultdict
from typing import overload

from pysar_core.binary import Buffer
from pysar_core.convert.midi.constants import (
    BEND_CENTER,
    BEND_STEP,
    CC_BANK_SELECT,
    CC_DATA_ENTRY,
    CC_NRPN,
    CC_NRPN_FINE,
    CC_RPN,
    CC_RPN_FINE,
    CONTROLLER_OPCODES,
    DATA_BITS,
    DEFAULT_LABEL,
    MASTER_VOLUME,
    MASTER_VOLUME_LEVEL_SIZE,
    MASTER_VOLUME_MAX,
    MAX_DATA,
    MAX_TIMEBASE,
    MICROSECONDS_PER_MINUTE,
    MIN_DIVIDED_TIMEBASE,
    PROGRAMS_PER_BANK,
    RPN_BEND_RANGE,
    RPN_NONE,
    TEMPO_SIZE,
)
from pysar_core.convert.midi.loops import loop_of
from pysar_core.formats import smf
from pysar_core.formats.smf import Event
from pysar_core.sequence.bytecode import Sequence
from pysar_core.sequence.commands import AllocTrack, Command, Data, Jump, Note, Opcode, OpenTrack, Simple
from pysar_core.sequence.dialect import WII, Dialect
from pysar_core.sequence.interpreter import MAX_TEMPO
from pysar_core.sequence.jaiseq.bytecode import Sequence as JaiSequence
from pysar_core.sequence.jaiseq.dialect import JaiDialect
from pysar_core.sequence.playing import DEFAULT_TIMEBASE


@overload
def from_midi(data: Buffer, *, label: str = DEFAULT_LABEL, dialect: Dialect = WII) -> Sequence: ...


@overload
def from_midi(data: Buffer, *, label: str | None = None, dialect: JaiDialect) -> JaiSequence: ...


def from_midi(data: Buffer, *, label: str | None = None, dialect: Dialect | JaiDialect = WII) -> Sequence | JaiSequence:
    """Convert a MIDI file into SEQ or JaiSeq bytecode.

    The dialect selects the sequence language. Each MIDI channel becomes a sequence track.
    JaiSeq uses its own track layout and voice allocation.

    Args:
        label: Entry label. None uses SEQ for SEQ bytecode or start for JaiSeq.
    """
    if isinstance(dialect, JaiDialect):
        from pysar_core.convert.midi import jaiseq

        if label is None:
            return jaiseq.from_midi(data, dialect=dialect)

        return jaiseq.from_midi(data, label=label, dialect=dialect)

    label = DEFAULT_LABEL if label is None else label
    midi = smf.read_midi(data)
    events = [event for track in midi.tracks for event in track]
    events.sort(key=lambda event: event.tick)
    timebase, scale = _timebase(midi.division)

    has_timebase = dialect.has(Opcode.TIMEBASE)
    # DS sequences have a fixed resolution of 48 ticks per quarter note.
    if not has_timebase:
        timebase, scale = DEFAULT_TIMEBASE, DEFAULT_TIMEBASE / midi.division

    loop_start, loop_end = loop_of(events)
    end = events[-1].tick if events else 0
    if loop_end is not None:
        end = loop_end

    channels, conductor = _by_channel(events, end)

    numbers = sorted(channels) or [0]
    builders = [_TrackBuilder(scale, dialect) for _ in numbers]
    first = builders[0]
    if has_timebase:
        first.add(0, Simple(opcode=Opcode.TIMEBASE, argument=timebase))

    for event in conductor:
        first.conductor_event(event)

    for builder, number in zip(builders, numbers, strict=True):
        for event in channels.get(number, []):
            builder.channel_event(event)

    scaled_end = round(end * scale)
    scaled_loop = round(loop_start * scale) if loop_start is not None else None
    bodies = [builder.commands(scaled_end, scaled_loop) for builder in builders]
    commands, start = _with_head(bodies)
    return Sequence(commands, {label: start}, dialect)


def _by_channel(events: list[Event], end: int) -> tuple[dict[int, list[Event]], list[Event]]:
    channels: dict[int, list[Event]] = defaultdict(list)
    others: list[Event] = []
    for event in events:
        if event.tick > end:
            break

        if event.is_channel_message:
            channels[event.channel].append(event)
        else:
            others.append(event)

    return channels, others


def _with_head(bodies: list[list[Command]]) -> tuple[list[Command | Data], Command]:
    head: list[Command] = [AllocTrack(tracks=(1 << len(bodies)) - 1)]
    head += [OpenTrack(track=number, target=body[0]) for number, body in enumerate(bodies) if number > 0]
    commands: list[Command | Data] = list(head)
    for body in bodies:
        commands += body

    return commands, head[0]


def _timebase(division: int) -> tuple[int, float]:
    """Choose an eight-bit SEQ timebase and the MIDI tick scaling factor.

    Prefer exact integer division to preserve evenly spaced events. Keep at least half the available resolution.
    """
    if division <= MAX_TIMEBASE:
        return division, 1.0

    factor = math.ceil(division / MAX_TIMEBASE)
    while division // factor >= MIN_DIVIDED_TIMEBASE:
        if division % factor == 0:
            return division // factor, 1 / factor

        factor += 1

    return MAX_TIMEBASE, MAX_TIMEBASE / division


class _TrackBuilder:
    """Accumulate one channel's SEQ commands by scaled tick."""

    def __init__(self, scale: float, dialect: Dialect) -> None:

        self.scale = scale

        self.dialect = dialect
        self.commands_by_tick: dict[int, list[Command]] = defaultdict(list)

        self.open_notes: dict[int, list[tuple[int, Note]]] = defaultdict(list)

        # Every note that has ended, with the ticks it starts and ends at.
        self.ended_notes: list[tuple[int, int, Note]] = []
        self.bank = 0
        self.rpn = RPN_NONE

    def add(self, tick: int, command: Command) -> None:
        self.commands_by_tick[tick].append(command)

    def channel_event(self, event: Event) -> None:
        tick = round(event.tick * self.scale)
        kind, data = event.kind, event.data
        if kind == smf.NOTE_ON and data[2] > 0:
            note = Note(key=data[1], velocity=data[2], length=0)
            self.open_notes[data[1]].append((tick, note))
            self.add(tick, note)
        elif kind in (smf.NOTE_OFF, smf.NOTE_ON):
            self._end_note(data[1], tick)
        elif kind == smf.CONTROL_CHANGE:
            self._control(tick, data[1], data[2])
        elif kind == smf.PROGRAM_CHANGE:
            program = self.bank * PROGRAMS_PER_BANK + data[1]
            self.add(tick, Simple(opcode=Opcode.PRG, argument=program))
        elif kind == smf.PITCH_BEND:
            bend = (data[1] | data[2] << DATA_BITS) - BEND_CENTER
            argument = bend // BEND_STEP
            self.add(tick, Simple(opcode=Opcode.PITCH_BEND, argument=argument))

    def conductor_event(self, event: Event) -> None:
        tick = round(event.tick * self.scale)
        if event.meta_type == smf.META_TEMPO:
            microseconds = int.from_bytes(event.body[:TEMPO_SIZE], "big")
            tempo = round(MICROSECONDS_PER_MINUTE / max(microseconds, 1))
            argument = min(max(tempo, 1), MAX_TEMPO)
            self.add(tick, Simple(opcode=Opcode.TEMPO, argument=argument))
        elif event.status == smf.SYSTEM_EXCLUSIVE:
            volume = _master_volume(event.body)
            if volume is not None:
                self.add(tick, Simple(opcode=Opcode.MAIN_VOLUME, argument=volume))

    def commands(self, end: int, loop_start: int | None) -> list[Command]:
        for key in list(self.open_notes):
            self._end_note(key, end, every=True)

        if loop_start is not None:
            self._restore_cut_notes(end, end - loop_start)

        commands: list[Command] = [Simple(opcode=Opcode.NOTE_WAIT, argument=0)]
        ticks = list(self.commands_by_tick)
        if loop_start is not None:
            # Events at the loop end belong to the next iteration.
            ticks = [tick for tick in ticks if tick < end]
            if loop_start not in ticks:
                ticks.append(loop_start)

        loop: Command | None = None
        now = 0
        for tick in sorted(ticks):
            if tick > now:
                commands.append(Simple(opcode=Opcode.WAIT, argument=tick - now))
                now = tick

            if tick == loop_start:
                # The initial jump lets the player recognize the loop at its start.
                loop = Simple(opcode=Opcode.WAIT, argument=0)
                commands += [Jump(target=loop), loop]

            commands += self.commands_by_tick.get(tick, [])

        if end > now:
            commands.append(Simple(opcode=Opcode.WAIT, argument=end - now))

        ending = Simple(opcode=Opcode.FIN) if loop is None else Jump(target=loop)
        commands.append(ending)
        return commands

    def _end_note(self, key: int, tick: int, *, every: bool = False) -> None:
        started = self.open_notes.get(key)
        while started:
            start, note = started.pop(0)

            # Zero-length SEQ notes remain held until an explicit release.
            note.length = max(tick - start, 1)
            self.ended_notes.append((start, tick, note))
            if not every:
                break

        if not started:
            self.open_notes.pop(key, None)

    def _restore_cut_notes(self, end: int, loop_ticks: int) -> None:
        """Lengthen the notes that the MIDI file cuts off at its loop's end.

        A looped MIDI file plays up to loopEnd, so a note that rings on from
        one round of the loop into the next is cut off there. The same note
        one round earlier is whole, because it sounds across loopStart. The
        cut note takes its length.

        A note left cut stops short on every round. The player then finds the
        loop one round late, because no round starts like the first.
        """
        lengths = {(start, note.key, note.velocity): stop - start for start, stop, note in self.ended_notes}
        for start, stop, note in self.ended_notes:
            if stop != end:
                continue

            whole = lengths.get((start - loop_ticks, note.key, note.velocity), 0)
            if whole > stop - start:
                note.length = whole

    def _control(self, tick: int, controller: int, value: int) -> None:
        opcode = CONTROLLER_OPCODES.get(controller)
        if opcode is not None:
            if self.dialect.has(opcode):
                self.add(tick, Simple(opcode=opcode, argument=value))
        elif controller == CC_BANK_SELECT:
            self.bank = value
        elif controller == CC_RPN:
            self.rpn = (value, self.rpn[1])
        elif controller == CC_RPN_FINE:
            self.rpn = (self.rpn[0], value)
        elif controller in (CC_NRPN, CC_NRPN_FINE):
            self.rpn = RPN_NONE
        elif controller == CC_DATA_ENTRY and self.rpn == RPN_BEND_RANGE:
            self.add(tick, Simple(opcode=Opcode.BEND_RANGE, argument=value))


def _master_volume(body: bytes) -> int | None:
    level_end = len(MASTER_VOLUME) + MASTER_VOLUME_LEVEL_SIZE
    if not body.startswith(MASTER_VOLUME) or len(body) < level_end:
        return None

    low, high = body[len(MASTER_VOLUME) : level_end]
    return round((low | high << DATA_BITS) * MAX_DATA / MASTER_VOLUME_MAX)
