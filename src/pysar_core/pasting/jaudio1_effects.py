"""Prepare and verify converted JAudio1 sound effects.

entry_of() discovers the setup routine used by an effect category. New effects inherit the category's spatial
settings from the shared engine. plays() checks converted code after installation in that engine.
"""

from collections import Counter
from collections.abc import Iterator

from pysar_core.errors import PysarCoreError
from pysar_core.model import SoundArchive
from pysar_core.model.items import Player, SequenceSound
from pysar_core.model.jaudio1.ids import place_of
from pysar_core.model.jaudio1.layout import layout_of
from pysar_core.model.jaudio1.sequences import player_settings, se_engine
from pysar_core.pasting import jaudio_targets
from pysar_core.pasting.jaiseq_syntax import items_copied
from pysar_core.pasting.jaiseq_writing import EffectEntry
from pysar_core.pasting.porting import JaiPort, _performed
from pysar_core.pasting.retiming import shifted
from pysar_core.pasting.score_comparing import differences
from pysar_core.pasting.scores import DEFAULTS, Language, Score, Setting, score_of
from pysar_core.platform import Family
from pysar_core.playback.sequences import banks_of, sequence_player
from pysar_core.sequence.commands import Command
from pysar_core.sequence.jaiseq.bytecode import ends_flow, references_of
from pysar_core.sequence.jaiseq.commands import Instruction, Item, Note, Wait
from pysar_core.sequence.jaiseq.jaudio1 import JAUDIO1
from pysar_core.sequence.jaiseq.jaudio1.clock import SUBFRAME_SECONDS
from pysar_core.sequence.jaiseq.jaudio1.opcodes import Opcode1
from pysar_core.sequence.jaiseq.jaudio1.se import SeEngine
from pysar_core.sequence.jaiseq.listing import reached
from pysar_core.sequence.jaiseq.tracks import track_number
from pysar_core.sequence.playing import Performance

ALWAYS = 0
SETUP_SHARE = 0.5
MAX_SETUP_ITEMS = 64
SECONDS_PER_MINUTE = 60
GAME_SETTINGS = frozenset({Setting.PAN, Setting.SURROUND, Setting.FX_SEND})


def entry_of(archive: SoundArchive, player: Player) -> EffectEntry | None:
    """Find a category setup for JAudio1 effects. Return None for other sound kinds."""
    if archive.family is not Family.JAUDIO1:
        return None

    if jaudio_targets.place_of(archive, player) is not jaudio_targets.Place.EFFECTS:
        return None

    sound = next((each for each in archive.sounds if each.player is player and isinstance(each, SequenceSound)), None)
    found = None if sound is None else place_of(archive, sound)
    layout = layout_of(archive)
    if sound is None or found is None or layout is None:
        return EffectEntry()

    assert isinstance(sound, SequenceSound)
    try:
        engine = se_engine(archive, layout, sound)
    except PysarCoreError:
        return EffectEntry()

    setup = setup_of(engine, found.category)
    items = None if setup is None else _subroutine(engine, setup)
    if setup is None or items is None:
        return EffectEntry()

    copies = items_copied(items)
    first = copies[id(setup)]
    assert isinstance(first, Command)
    return EffectEntry(first, tuple(copies[id(item)] for item in items))


def setup_of(engine: SeEngine, category: int) -> Command | None:
    """Find the routine called first by at least half the effect tracks in this category."""
    table = engine.tables[category] if 0 <= category < len(engine.tables) else None
    if table is None:
        return None

    sequence = engine.sequence
    positions = sequence.positions()
    called: Counter[int] = Counter()
    by_id: dict[int, Command] = {}
    tracks = 0
    for entry in dict.fromkeys(table.targets):
        for child in _opened(sequence.commands, positions, entry):
            tracks += 1
            first = _first_call(sequence.commands, positions, child)
            if first is not None:
                called[id(first)] += 1
                by_id[id(first)] = first

    if not called:
        return None

    most, count = called.most_common(1)[0]
    return by_id[most] if count >= SETUP_SHARE * tracks else None


def _subroutine(engine: SeEngine, setup: Command) -> list[Item] | None:
    sequence = engine.sequence
    found = reached(sequence, setup)
    if len(found) > MAX_SETUP_ITEMS:
        return None

    items = [item for item in sequence.commands if item in found]
    inside = {id(item) for item in items}
    if any(id(each) not in inside for item in items for each in references_of(item)):
        return None

    return items


def rate_of(archive: SoundArchive, sound: SequenceSound) -> tuple[int, int] | None:
    """Return a constant tempo and timebase pair or None when playback cannot determine them."""
    try:
        player = sequence_player(archive, sound, voices=banks_of(archive, sound))
        score = score_of(_performed(player), Language.JAUDIO1)
    except PysarCoreError:
        return None

    if len(score.tempos) > 1:
        return None

    return score.tempos[0][1], score.timebase


def plays(archive: SoundArchive, sound: SequenceSound, score: Score, port: JaiPort) -> bool:
    """Verify installed effect playback while allowing category-controlled spatial settings."""
    try:
        settings = player_settings(archive, sound)
        player = sequence_player(archive, sound, voices=banks_of(archive, sound))
        performance = _performed(player)
    except PysarCoreError:
        return False

    request = settings.get("request")
    if request is None or not _by_tempo(score, performance):
        return False

    prefix = tuple(request.path)
    tracks = {track_number((*prefix, *path)): number for path, number in port.paths.items()}
    played = score_of(performance, Language.JAUDIO1)
    later = _later(score, played)
    if later is None:
        return False

    expected = shifted(score, later)
    played = score_of(performance, Language.JAUDIO1, loop=expected.loop)
    found = differences(expected, played, tracks=tracks, instruments=port.instruments, left_out=GAME_SETTINGS)
    return not found


def sets_game_settings(score: Score) -> bool:
    return any(
        change.setting in GAME_SETTINGS and change.value != DEFAULTS[change.setting]
        for track in score.tracks.values()
        for change in track.changes
    )


def _by_tempo(score: Score, performance: Performance) -> bool:
    tempo = score.tempos[0][1]
    ticks_per_second = tempo * score.timebase / SECONDS_PER_MINUTE
    last = max(performance.events, key=lambda event: event.tick, default=None)
    if ticks_per_second <= 0 or last is None:
        return ticks_per_second > 0

    expected = last.tick / ticks_per_second
    return abs(last.time - expected) <= 1 / ticks_per_second + SUBFRAME_SECONDS


def _later(expected: Score, played: Score) -> int | None:
    firsts = [_first_tick(each) for each in (expected, played)]
    if firsts[0] is None or firsts[1] is None:
        return 0 if firsts == [None, None] else None

    later = firsts[1] - firsts[0]
    return later if later >= 0 else None


def _first_tick(score: Score) -> int | None:
    return min((note.tick for track in score.tracks.values() for note in track.notes), default=None)


def _opened(commands: list[Item], positions: dict[Item, int], entry: Command) -> Iterator[Command]:
    for item in _flow(commands, positions, entry):
        if isinstance(item, Instruction) and item.opcode == Opcode1.OPEN_TRACK:
            target = item.operands[1]
            if isinstance(target, Command):
                yield target


def _first_call(commands: list[Item], positions: dict[Item, int], start: Command) -> Command | None:
    for item in _flow(commands, positions, start):
        if isinstance(item, Note | Wait):
            return None

        if isinstance(item, Instruction) and item.opcode == Opcode1.CALL_F and item.operands[0] == ALWAYS:
            target = item.operands[1]
            return target if isinstance(target, Command) else None

    return None


def _flow(commands: list[Item], positions: dict[Item, int], start: Command) -> Iterator[Command]:
    index = positions.get(start)
    if index is None:
        return

    while index < len(commands):
        item = commands[index]
        if not isinstance(item, Command):
            return

        yield item
        if ends_flow(item, JAUDIO1):
            return

        index += 1
