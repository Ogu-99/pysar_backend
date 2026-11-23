"""Find sequence settings that select different waves.

sequence_variations() explores a bounded set of SEQ random draws and shared-variable states.
A sound that plays nothing heard on its own also gets the variables the game sets tried.
JaiSeq sounds use the game's music states and port presets instead.
"""

from collections.abc import Iterable
from dataclasses import replace
from itertools import groupby
from operator import attrgetter

from pysar_core.errors import UnsupportedError
from pysar_core.game_audio.jaudio.info import game_variations
from pysar_core.model import SoundArchive, sources
from pysar_core.model.items import SequenceSound, Sound, describe
from pysar_core.opening import Source, open
from pysar_core.playback.options import Variation
from pysar_core.playback.sequences import banks_of, sequence_player
from pysar_core.rendering.engine import file_values
from pysar_core.rendering.instruments import Banks
from pysar_core.sequence.commands import FULL_VOLUME
from pysar_core.sequence.events import Event, NoteOn, PlayerChange, PlayerParameter, TrackChange, TrackParameter
from pysar_core.sequence.languages import SeqLanguage, language_of
from pysar_core.sequence.player import Player
from pysar_core.sequence.playing import perform
from pysar_core.sequence.variables import GLOBAL_VARIABLES, VARIABLE_DEFAULT

MAX_RANDOM_DRAWS = 16
MAX_DRAW_VALUES = 64
MAX_SEARCH_PLAYS = 128
# Five seconds at the default tempo captures early sound-effect choices without replaying long loops.
SEARCH_TICKS = 480


MAX_VARIABLE_STATES = 8


# Partners in Time uses program choices to select among 188 voice clips.
MAX_PROGRAM_TRIES = 256

# The value tried for a variable the game sets, when nothing is heard without
# it. NSMBWii's moving lifts take their volume from one. 127 is the loudest.
GAME_VALUE = FULL_VOLUME

# A note isn't heard while one of these volumes of its track is 0.
TRACK_VOLUMES = (TrackParameter.VOLUME, TrackParameter.VOLUME2)


Waves = frozenset[tuple[int, int]]

State = dict[int, int]


def sequence_variations(source: Source, name: Sound | str | int) -> list[Variation]:
    """Find distinct wave selections for an archive sequence sound.

    Return an empty list when the default playback is the only selection. Search limits can omit less common selections.
    """
    archive = open(source)
    if not isinstance(archive, SoundArchive):
        raise UnsupportedError(f"sequence variations require an archive, got {archive.magic!r}")

    sound = sources.find_sound(archive, name)
    if not isinstance(sound, SequenceSound):
        raise UnsupportedError(f"sequence variations require a sequence sound, got {describe(sound)}")

    if not isinstance(language_of(archive.family), SeqLanguage):
        return game_variations(archive, sound)

    search = _VariationSearch(archive, sound)
    search.run()
    found = list(search.found.values())

    # Keep one variation if the default state is silent until the game chooses
    # a program or sets a variable.
    if len(found) == 1 and search.own_waves:
        return []

    return found


class _VariationSearch:
    def __init__(self, archive: SoundArchive, sound: SequenceSound) -> None:
        self.archive = archive
        self.sound = sound
        self.banks = banks_of(archive, sound)
        self.found: dict[Waves, Variation] = {}

        self.own_waves: Waves = frozenset()

        self.states: list[State] = [{}]
        self.tries = 0
        self.program_tries = 0

    def run(self) -> None:
        for state in self.states:
            self._from_state(state)

    def _from_state(self, state: State) -> None:
        first = Variation(variables=state)
        player, waves = self._play(first)
        self._add(first, waves)
        if not state:
            self.own_waves = waves

        for draw in player.draws[:MAX_RANDOM_DRAWS]:
            low, high = sorted((draw.minimum, draw.maximum))
            values = high - low + 1
            if values > MAX_DRAW_VALUES or self.tries + values > MAX_SEARCH_PLAYS:
                continue

            for value in range(low, high + 1):
                variation = Variation(variables=state, choices={draw.number: value})
                self._add(variation, self._play(variation)[1])

        for number in player.program_variables:
            if number not in state:
                self._try_programs(state, number)

        # Nothing heard can mean the sequence waits for a value from the game.
        # Program variables got every program above.
        if not waves:
            for number in player.input_variables:
                if number not in state and number not in player.program_variables:
                    variation = Variation(variables={**state, number: GAME_VALUE})
                    self._add(variation, self._play(variation)[1])

    def _try_programs(self, state: State, number: int) -> None:
        for program in _programs_of(self.banks):
            if self.program_tries >= MAX_PROGRAM_TRIES:
                return

            self.program_tries += 1
            variation = Variation(variables={**state, number: program})
            self._add(variation, self._waves_of(variation)[1])

    def _play(self, variation: Variation) -> tuple[Player, Waves]:
        self.tries += 1
        player, waves = self._waves_of(variation)
        state = {
            number: player.variables[number]
            for number in GLOBAL_VARIABLES
            if player.variables[number] != VARIABLE_DEFAULT
        }
        if state not in self.states and len(self.states) < MAX_VARIABLE_STATES:
            self.states.append(state)

        return player, waves

    def _waves_of(self, variation: Variation) -> tuple[Player, Waves]:
        player = sequence_player(self.archive, self.sound, variation, record_draws=True, voices=self.banks)

        assert isinstance(player, Player)
        return player, _waves_played(player, self.banks)

    def _add(self, variation: Variation, waves: Waves) -> None:
        if waves and waves not in self.found:
            self.found[waves] = replace(variation, description=_description(waves))


def _programs_of(banks: Banks) -> list[int]:
    numbers = {
        number
        for instruments in banks.banks
        if instruments is not None
        for number, program in enumerate(instruments.bank.programs)
        if program is not None
    }
    return sorted(numbers)


def _waves_played(player: Player, banks: Banks) -> Waves:
    with file_values():
        events = perform(player, max_ticks=SEARCH_TICKS).events

    waves = set()
    for event in _heard_notes(events):
        bank = banks.bank(event.bank)
        instrument = None
        if bank is not None:
            instrument = bank.find(event.program, event.key, event.velocity)

        if instrument is not None:
            waves.add((event.bank, instrument.wave))

    return frozenset(waves)


def _heard_notes(events: Iterable[Event]) -> list[NoteOn]:
    """Return the notes that start a voice and are heard at some point.

    A note is heard while its velocity, its track's volumes and the main volume
    are all above 0. A note that starts unheard counts once its track gets
    louder, even if the note has ended by then.
    """
    heard: list[NoteOn] = []
    unheard: dict[int, list[NoteOn]] = {}
    volumes: dict[tuple[int, TrackParameter], int] = {}
    main_volume = FULL_VOLUME

    # The player reports a track's settings after the notes of the same tick.
    # So the notes of a tick are judged once all of its events are in.
    for _, at_tick in groupby(events, key=attrgetter("tick")):
        for event in at_tick:
            if isinstance(event, NoteOn) and not event.continues and event.velocity > 0:
                unheard.setdefault(event.track, []).append(event)
            elif isinstance(event, TrackChange) and event.parameter in TRACK_VOLUMES:
                volumes[event.track, event.parameter] = event.value
            elif isinstance(event, PlayerChange) and event.parameter is PlayerParameter.MAIN_VOLUME:
                main_volume = event.value

        if main_volume <= 0:
            continue

        for track in list(unheard):
            if all(volumes.get((track, volume), FULL_VOLUME) > 0 for volume in TRACK_VOLUMES):
                heard.extend(unheard.pop(track))

    return heard


def _description(waves: Waves) -> str:
    names = [f"{wave}" if bank == 0 else f"{wave} of bank {bank}" for bank, wave in sorted(waves)]
    if len(names) == 1:
        return f"Wave {names[0]}"

    return f"Waves {', '.join(names[:-1])} and {names[-1]}"
