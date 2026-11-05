"""Convert Standard MIDI Files into JAudio1 or JAudio2 sequence bytecode.

from_midi() selects command encoding from the JaiSeq dialect. JAudio1 uses direct child tracks.
JAudio2 uses nested tracks to match the game music layout. Extra tracks provide additional note voices.
Sustain and loop state are preserved within the target engine's track and voice limits.
"""

import enum
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

from pysar_core.binary import Buffer
from pysar_core.convert.midi.constants import (
    BEND_CENTER,
    CC_BANK_SELECT,
    CC_DAMPER,
    CC_DATA_ENTRY,
    CC_EXPRESSION,
    CC_NRPN,
    CC_NRPN_FINE,
    CC_PAN,
    CC_RPN,
    CC_RPN_FINE,
    CC_VOLUME,
    DATA_BITS,
    MAX_DATA,
    MICROSECONDS_PER_MINUTE,
    PAN_STEPS,
    RPN_BEND_RANGE,
    RPN_NONE,
    TEMPO_SIZE,
)
from pysar_core.convert.midi.loops import loop_of
from pysar_core.formats import smf
from pysar_core.formats.smf import Event
from pysar_core.sequence.commands import Command, Data
from pysar_core.sequence.jaiseq.bytecode import Sequence
from pysar_core.sequence.jaiseq.commands import VOICES, Condition, Instruction, Note, NoteOff, Opcode, Wait
from pysar_core.sequence.jaiseq.dialect import JAUDIO2, JaiDialect
from pysar_core.sequence.jaiseq.jaudio1.opcodes import PARAM, REG, SOURCE_LETTERS, SOURCE_SHIFT, Opcode1, RegOperation
from pysar_core.sequence.jaiseq.jaudio1.registers import PARAMETER_SCALE as JAUDIO1_SCALE
from pysar_core.sequence.jaiseq.jaudio1.tracks import BEND_SENSE, PAN_ARGUMENTS, Register1, Timed1
from pysar_core.sequence.jaiseq.registers import SpecialRegister
from pysar_core.sequence.jaiseq.settings import PARAMETER_SCALE as JAUDIO2_SCALE
from pysar_core.sequence.jaiseq.stored import VARIABLE_LENGTH_BITS
from pysar_core.sequence.jaiseq.tracks import MAX_CHILDREN, Timed

DEFAULT_LABEL = "start"
DEFAULT_TEMPO = 120
MAX_TEMPO = 0xFFFF

MIDI_BEND_RANGE = 2
DEFAULT_LEVEL = MAX_DATA
DEFAULT_PAN = PAN_STEPS // 2

DAMPER_DOWN = 64
U8 = 0xFF
U16 = 0xFFFF
U24 = 0xFFFFFF


NOTE_VOICES = range(1, VOICES)


JAUDIO2_LANES: list[tuple[int, ...]] = [
    *((0, index) for index in range(1, MAX_CHILDREN)),
    *((1, index) for index in range(MAX_CHILDREN)),
]
JAUDIO1_LANES: list[tuple[int, ...]] = [(index,) for index in range(MAX_CHILDREN)]


PARAM_W = PARAM | SOURCE_LETTERS.index("w") << SOURCE_SHIFT
REG_LOAD_B = REG | SOURCE_LETTERS.index("b") << SOURCE_SHIFT | RegOperation.LOAD
REG_LOAD_W = REG | SOURCE_LETTERS.index("w") << SOURCE_SHIFT | RegOperation.LOAD


PARENT_PAN_WEIGHT = PAN_ARGUMENTS + 4


def from_midi(data: Buffer, *, label: str = DEFAULT_LABEL, dialect: JaiDialect = JAUDIO2, bank: int = 0) -> Sequence:
    """Build sequence tracks and release or loop their notes at the MIDI end.

    Args:
        bank: Initial instrument bank for channels without a MIDI bank-select event.
    """
    midi = smf.read_midi(data)
    events = [event for track in midi.tracks for event in track]
    events.sort(key=lambda event: event.tick)
    loop_start, loop_end = loop_of(events)
    end = events[-1].tick if events else 0
    if loop_end is not None:
        end = loop_end

    looping = loop_start is not None
    channels, tempos = _read_events(events, end, looping=looping, bank=bank)
    writer = JAudio1Writer() if dialect.generation == 1 else JAudio2Writer()
    lanes = _lanes(channels, writer.lanes)
    builder = _Builder(writer, end, loop_start, bank)
    commands, first = builder.build(midi.division, tempos, lanes)
    return Sequence(list(commands), {label: first}, dialect)


class Kind(enum.Enum):
    PROGRAM = enum.auto()

    VOLUME = enum.auto()
    PAN = enum.auto()

    BEND = enum.auto()
    BEND_RANGE = enum.auto()
    TEMPO = enum.auto()


DEFAULTS: dict[Kind, object] = {
    Kind.PROGRAM: (0, 0),
    Kind.VOLUME: DEFAULT_LEVEL,
    Kind.PAN: DEFAULT_PAN,
    Kind.BEND: 0,
    Kind.BEND_RANGE: MIDI_BEND_RANGE,
    Kind.TEMPO: DEFAULT_TEMPO,
}


Setting = tuple[int, Kind, object]


@dataclass(eq=False, slots=True)
class _Note:
    start: int
    key: int
    velocity: int
    end: int | None = None


@dataclass(slots=True)
class _Channel:
    notes: list[_Note] = field(default_factory=list)
    settings: list[Setting] = field(default_factory=list)

    sounding: dict[int, list[_Note]] = field(default_factory=dict)
    held: list[_Note] = field(default_factory=list)
    damper: bool = False
    volume: int = MAX_DATA
    expression: int = MAX_DATA
    bank: int = 0
    rpn: tuple[int, int] = RPN_NONE

    def take(self, event: Event, *, starts: bool) -> None:
        tick, kind, data = event.tick, event.kind, event.data
        if kind == smf.NOTE_ON and data[2] > 0:
            if starts:
                self._start(tick, data[1], data[2])
        elif kind in (smf.NOTE_OFF, smf.NOTE_ON):
            self._release(tick, data[1])
        elif kind == smf.CONTROL_CHANGE:
            self._control(tick, data[1], data[2])
        elif kind == smf.PROGRAM_CHANGE:
            self.settings.append((tick, Kind.PROGRAM, (self.bank, data[1])))
        elif kind == smf.PITCH_BEND:
            bend = (data[1] | data[2] << DATA_BITS) - BEND_CENTER
            self.settings.append((tick, Kind.BEND, bend))

    def finish(self, end: int) -> None:
        for notes in self.sounding.values():
            for note in notes:
                _end(note, end)

        for note in self.held:
            _end(note, end)

        self.sounding.clear()
        self.held.clear()

    def _start(self, tick: int, key: int, velocity: int) -> None:
        # Repeated keys replace notes still held by the sustain pedal.

        for note in [note for note in self.held if note.key == key]:
            self.held.remove(note)
            _end(note, tick)

        note = _Note(tick, key, velocity)
        self.notes.append(note)
        self.sounding.setdefault(key, []).append(note)

    def _release(self, tick: int, key: int) -> None:
        notes = self.sounding.get(key)
        if not notes:
            return

        note = notes.pop(0)
        if self.damper:
            self.held.append(note)
        else:
            _end(note, tick)

    def _control(self, tick: int, controller: int, value: int) -> None:
        if controller in (CC_VOLUME, CC_EXPRESSION):
            if controller == CC_VOLUME:
                self.volume = value
            else:
                self.expression = value

            level = round(self.volume * self.expression / MAX_DATA)
            self.settings.append((tick, Kind.VOLUME, level))
        elif controller == CC_PAN:
            self.settings.append((tick, Kind.PAN, value))
        elif controller == CC_DAMPER:
            self.damper = value >= DAMPER_DOWN
            if not self.damper:
                for note in self.held:
                    _end(note, tick)

                self.held.clear()
        elif controller == CC_BANK_SELECT:
            self.bank = value
        elif controller == CC_RPN:
            self.rpn = (value, self.rpn[1])
        elif controller == CC_RPN_FINE:
            self.rpn = (self.rpn[0], value)
        elif controller in (CC_NRPN, CC_NRPN_FINE):
            self.rpn = RPN_NONE
        elif controller == CC_DATA_ENTRY and self.rpn == RPN_BEND_RANGE:
            self.settings.append((tick, Kind.BEND_RANGE, value))


def _end(note: _Note, tick: int) -> None:

    note.end = max(tick, note.start + 1)


def _read_events(
    events: list[Event], end: int, *, looping: bool, bank: int = 0
) -> tuple[dict[int, _Channel], list[Setting]]:
    channels: dict[int, _Channel] = {}
    tempos: list[Setting] = []
    for event in events:
        if event.tick > end:
            break

        at_end = looping and event.tick == end
        if event.is_channel_message:
            channel = channels.setdefault(event.channel, _Channel(bank=bank))
            ends_note = event.kind == smf.NOTE_OFF or (event.kind == smf.NOTE_ON and event.data[2] == 0)
            if not at_end or ends_note:
                channel.take(event, starts=not at_end)
        elif event.meta_type == smf.META_TEMPO and not at_end:
            microseconds = int.from_bytes(event.body[:TEMPO_SIZE], "big")
            tempo = round(MICROSECONDS_PER_MINUTE / max(microseconds, 1))
            tempos.append((event.tick, Kind.TEMPO, min(max(tempo, 1), MAX_TEMPO)))

    for channel in channels.values():
        channel.finish(end)

    return channels, tempos


@dataclass(eq=False, slots=True)
class _Lane:
    path: tuple[int, ...]
    channel: _Channel
    notes: list[tuple[_Note, int]] = field(default_factory=list)


def _lanes(channels: dict[int, _Channel], paths: list[tuple[int, ...]]) -> list[_Lane]:
    free_paths = iter(paths)
    lanes: dict[int, list[_Lane]] = {}
    for number, channel in sorted(channels.items()):
        if not channel.notes and not channel.settings:
            continue

        path = next(free_paths, None)
        if path is not None:
            lanes[number] = [_Lane(path, channel)]

    sounding: dict[int, dict[tuple[int, int], _Note]] = defaultdict(dict)
    every = [
        (note.start, number, index, note)
        for number, channel in channels.items()
        if number in lanes
        for index, note in enumerate(channel.notes)
    ]
    for start, number, _, note in sorted(every, key=lambda entry: entry[:3]):
        own = lanes[number]
        voices = sounding[number]
        for used, other in list(voices.items()):
            if other.end is not None and other.end <= start:
                del voices[used]

        place = _free_voice(own, voices)
        path = next(free_paths, None) if place is None else None
        if path is not None:
            own.append(_Lane(path, own[0].channel))
            place = (len(own) - 1, NOTE_VOICES[0])
        elif place is None:
            place = _steal(own, voices, start)

        voices[place] = note
        own[place[0]].notes.append((note, place[1]))

    return [lane for number in sorted(lanes) for lane in lanes[number]]


def _free_voice(own: list[_Lane], voices: dict[tuple[int, int], _Note]) -> tuple[int, int] | None:
    for index in range(len(own)):
        for voice in NOTE_VOICES:
            if (index, voice) not in voices:
                return index, voice

    return None


def _steal(own: list[_Lane], voices: dict[tuple[int, int], _Note], start: int) -> tuple[int, int]:
    place, oldest = min(voices.items(), key=lambda entry: entry[1].start)
    if oldest.start >= start:
        lane = own[place[0]]
        lane.notes = [entry for entry in lane.notes if entry[0] is not oldest]
    else:
        oldest.end = start

    del voices[place]
    return place


class JAudio2Writer:
    """Encode MIDI settings as JAudio2 track commands."""

    lanes = JAUDIO2_LANES

    longest_wait = (1 << VARIABLE_LENGTH_BITS * JAUDIO2.variable_length_bytes) - 1

    def waits(self, ticks: int) -> list[Command]:
        return [Wait(part) for part in _parts(ticks, self.longest_wait)]

    def note_on(self, key: int, voice: int, velocity: int) -> Command:
        return Note(key, voice, velocity, None)

    def note_off(self, voice: int) -> Command:
        return NoteOff(voice)

    def setup(self) -> list[Command]:
        return []

    def timebase(self, timebase: int) -> list[Command]:
        return [Instruction(Opcode.REG_LOAD, (SpecialRegister.TIMEBASE, timebase))]

    def open_track(self, index: int, target: Command) -> Command:
        return Instruction(Opcode.OPEN_TRACK, (index, target))

    def jump(self, target: Command) -> Command:
        return Instruction(Opcode.JMP, (target,))

    def finish(self) -> Command:
        return Instruction(Opcode.FINISH)

    def setting(self, kind: Kind, value: object) -> list[Command]:
        if kind is Kind.PROGRAM:
            bank, program = _pair(value)
            return [Instruction(Opcode.BANK, (bank,)), Instruction(Opcode.PRG, (program,))]

        number = _number(value)
        if kind is Kind.VOLUME:
            return [Instruction(Opcode.PARAM_E, (Timed.VOLUME, number))]

        if kind is Kind.PAN:
            pan = round(number * JAUDIO2_SCALE / PAN_STEPS)
            return [Instruction(Opcode.PARAM_I, (Timed.PAN, pan))]

        if kind is Kind.BEND:
            # JaiSeq pitch uses 32768 units for four times the bend range in semitones.
            return [Instruction(Opcode.PARAM_I, (Timed.PITCH, number & U16))]

        if kind is Kind.BEND_RANGE:
            register = SpecialRegister.BEND_SENSE
            return [Instruction(Opcode.REG_LOAD, (register, number & U8))]

        return [Instruction(Opcode.TEMPO, (number,))]


class JAudio1Writer:
    """Encode MIDI settings as JAudio1 track commands."""

    lanes = JAUDIO1_LANES
    longest_wait = U24

    def waits(self, ticks: int) -> list[Command]:

        return [
            Wait(part) if part <= U16 else Instruction(Opcode1.WAIT_3, (part,))
            for part in _parts(ticks, self.longest_wait)
        ]

    def note_on(self, key: int, voice: int, velocity: int) -> Command:
        return Note(key, voice, velocity, None)

    def note_off(self, voice: int) -> Command:
        return NoteOff(voice)

    def setup(self) -> list[Command]:
        return [Instruction(REG_LOAD_W, (PARENT_PAN_WEIGHT, 0))]

    def timebase(self, timebase: int) -> list[Command]:
        return [Instruction(Opcode1.TIME_BASE, (timebase,))]

    def open_track(self, index: int, target: Command) -> Command:
        return Instruction(Opcode1.OPEN_TRACK, (index, target))

    def jump(self, target: Command) -> Command:

        return Instruction(Opcode1.JMP_F, (Condition.ALWAYS, target))

    def finish(self) -> Command:
        return Instruction(Opcode1.FINISH)

    def setting(self, kind: Kind, value: object) -> list[Command]:
        if kind is Kind.PROGRAM:
            bank, program = _pair(value)
            return [
                Instruction(REG_LOAD_B, (Register1.BANK, bank)),
                Instruction(REG_LOAD_B, (Register1.PROGRAM, program)),
            ]

        number = _number(value)
        if kind is Kind.VOLUME:
            # JAudio1 takes linear amplitude. MIDI volume uses a squared response.
            level = (number / MAX_DATA) ** 2
            volume = min(round(level * JAUDIO1_SCALE), JAUDIO1_SCALE - 1)
            return [Instruction(PARAM_W, (Timed1.VOLUME, int(volume)))]

        if kind is Kind.PAN:
            pan = round(number * JAUDIO1_SCALE / PAN_STEPS)
            return [Instruction(PARAM_W, (Timed1.PAN, pan))]

        if kind is Kind.BEND:
            # JAudio1 uses the same pitch scale as JAudio2.
            return [Instruction(PARAM_W, (Timed1.PITCH, number & U16))]

        if kind is Kind.BEND_RANGE:
            return [Instruction(REG_LOAD_B, (BEND_SENSE, number & U8))]

        return [Instruction(Opcode1.TEMPO, (number,))]


Writer = JAudio1Writer | JAudio2Writer


def _parts(ticks: int, longest: int) -> list[int]:
    whole, rest = divmod(ticks, longest)
    return [longest] * whole + ([rest] if rest else [])


def _pair(value: object) -> tuple[int, int]:
    assert isinstance(value, tuple)
    first, second = value
    return int(first), int(second)


def _number(value: object) -> int:
    assert isinstance(value, int)
    return value


@dataclass(slots=True)
class _Tick:
    offs: list[Command] = field(default_factory=list)
    settings: list[Command] = field(default_factory=list)
    ons: list[Command] = field(default_factory=list)

    def commands(self) -> list[Command]:
        return [*self.offs, *self.settings, *self.ons]


class _Builder:
    def __init__(self, writer: Writer, end: int, loop_start: int | None, bank: int = 0) -> None:
        self.writer = writer
        self.end = end
        self.loop_start = loop_start

        self.defaults = {**DEFAULTS, Kind.PROGRAM: (bank, 0)}

    def build(self, timebase: int, tempos: list[Setting], lanes: list[_Lane]) -> tuple[list[Command | Data], Command]:
        writer = self.writer
        played = [self._lane(lane) for lane in lanes]
        opens: dict[tuple[int, ...], list[Command]] = defaultdict(list)
        for lane, body in zip(lanes, played, strict=True):
            *parent, index = lane.path
            opens[tuple(parent)].append(writer.open_track(index, body[0]))

        managers = []
        for path in sorted(key for key in opens if key):
            body = self._track(opens[path], {}, wait_to_end=True)
            managers.append(body)
            opens[()].append(writer.open_track(path[0], body[0]))

        settings = list(tempos)
        if not any(tick == 0 for tick, _, _ in tempos):
            settings.insert(0, (0, Kind.TEMPO, DEFAULT_TEMPO))

        head = [*writer.setup(), *writer.timebase(timebase)]
        if isinstance(writer, JAudio2Writer):
            # Galaxy opens parent tracks before setting the root timebase.
            head = [*opens[()], *head]
        else:
            head = [*head, *opens[()]]

        root = self._track(head, self._settings(settings), wait_to_end=True)
        commands: list[Command | Data] = [*root]
        for body in [*managers, *played]:
            commands += body

        return commands, root[0]

    def _lane(self, lane: _Lane) -> list[Command]:
        writer = self.writer
        settings = list(lane.channel.settings)
        kinds = {kind for _, kind, _ in settings}
        defaults: list[Setting] = []
        if not any(tick == 0 and kind is Kind.PROGRAM for tick, kind, _ in settings):
            defaults.append((0, Kind.PROGRAM, self.defaults[Kind.PROGRAM]))

        # Override JaiSeq's default 12-semitone range with MIDI's 2-semitone range.
        if kinds & {Kind.BEND, Kind.BEND_RANGE}:
            defaults.append((0, Kind.BEND_RANGE, MIDI_BEND_RANGE))

        ticks = self._settings([*defaults, *settings])
        closing: list[Command] = []
        for note, voice in lane.notes:
            assert note.end is not None
            ticks[note.start].ons.append(writer.note_on(note.key, voice, note.velocity))
            off = writer.note_off(voice)
            if self.loop_start is not None and note.end >= self.end:
                closing.append(off)
            else:
                ticks[note.end].offs.append(off)

        return self._track([], ticks, wait_to_end=False, closing=closing)

    def _settings(self, settings: list[Setting]) -> dict[int, _Tick]:
        writer, loop_start = self.writer, self.loop_start
        ticks: dict[int, _Tick] = defaultdict(_Tick)
        if loop_start is not None:
            settings = [setting for setting in settings if setting[0] < self.end]
            before = _state(setting for setting in settings if setting[0] < loop_start)
            after = _state(settings)
            at_start = {kind for tick, kind, _ in settings if tick == loop_start}
            for kind, value in after.items():
                old = before.get(kind, self.defaults[kind])
                if kind not in at_start and old != value:
                    ticks[loop_start].settings += writer.setting(kind, old)

        for tick, kind, value in settings:
            ticks[tick].settings += writer.setting(kind, value)

        return ticks

    def _track(
        self, head: list[Command], ticks: dict[int, _Tick], *, wait_to_end: bool, closing: Iterable[Command] = ()
    ) -> list[Command]:
        writer, loop_start, end = self.writer, self.loop_start, self.end
        commands = list(head)
        order = set(ticks)
        if loop_start is not None:
            order.add(loop_start)

        now = 0
        loop = None
        for tick in sorted(order):
            if tick > now:
                commands += writer.waits(tick - now)
                now = tick

            if tick == loop_start:
                loop = len(commands)

            if tick in ticks:
                commands += ticks[tick].commands()

        if (wait_to_end or loop is not None) and end > now:
            commands += writer.waits(end - now)

        commands += closing
        if loop is None:
            commands.append(writer.finish())
            return commands

        # The initial jump lets loop detection find the first iteration.
        target = commands[loop]
        commands.insert(loop, writer.jump(target))
        commands.append(writer.jump(target))
        return commands


def _state(settings: Iterable[Setting]) -> dict[Kind, object]:
    return {kind: value for _, kind, value in settings}
