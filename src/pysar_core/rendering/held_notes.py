import enum
from collections.abc import Callable, Iterable, Mapping, Set

from pysar_core.rendering.engine import NoteLoop, file_values
from pysar_core.sequence.events import Event, NoteOn, TrackStart
from pysar_core.sequence.heard_ahead import Ahead, Budget, HeardAhead
from pysar_core.sequence.holding import QUIET_VELOCITY, Foresight, HoldWatch
from pysar_core.sequence.loops import Loop
from pysar_core.sequence.playing import SequencePlayer
from pysar_core.sequence.voices import VoiceModel

Looping = Mapping[int, tuple[int, NoteLoop]]


class _Unknown(enum.Enum):
    UNKNOWN = enum.auto()


_UNKNOWN = _Unknown.UNKNOWN
QUIET_GAP_FRAMES = 8


class Holding:

    def __init__(
        self,
        foresee: Callable[[], SequencePlayer],
        frame_seconds: float,
        *,
        looks_ahead: bool = True,
        known: Ahead | None = None,
    ) -> None:
        self._foresee = foresee
        self._frame_seconds = frame_seconds
        self._foresight: Foresight | None = None
        self._watch = HoldWatch()
        self._held_loop: tuple[Loop, bool] | None = None
        self._notes = 0
        self._heard_notes = 0
        self._last_note = -1
        self._dated_loop = None if known is None else known.heard
        self._known = known
        self._looks_ahead = looks_ahead and known is None
        self._heard_ahead: HeardAhead | None = None
        self._own: tuple[Loop | None, int] | None = None
        self._tracks: set[int] = set()
        self._pending: tuple[int, int, int | None] | None = None
        self._held_since: int | None = None
        self._budget = Budget()

    def begin(self) -> None:
        self._budget.begin()

    def spend(self) -> None:
        if self._known is not None or len(self._tracks) < 2:
            return

        # Unless what plays ahead for the loop of what's heard finds that
        if self._heard_ahead is not None or self._own is not None:
            return

        seconds = self._budget.left()
        if seconds > 0:
            with file_values(), self._budget.spending():
                self._foreseen().play_ahead(seconds)

    def look_ahead(self, voices: VoiceModel) -> None:
        if self._looks_ahead and self._heard_ahead is None:
            self._heard_ahead = HeardAhead(self._foresee, voices)
            self._looks_ahead = False

    def heard_bound(self, player: SequencePlayer) -> int | None:
        ahead = self._heard_ahead
        if ahead is None or player.loop is not None:
            return None

        with file_values(), self._budget.spending():
            bound = ahead.bound(player.tick, self._budget.left())

        self._heard_done(ahead)

        return bound

    def add(self, events: Iterable[Event]) -> None:
        events = list(events)
        self._watch.add(events)
        for event in events:
            if isinstance(event, TrackStart):
                self._tracks.add(event.track)
            elif isinstance(event, NoteOn):
                self._notes += 1
                self._last_note = event.tick
                if event.velocity > QUIET_VELOCITY:
                    self._heard_notes += 1

    def goes_quiet(
        self,
        player: SequencePlayer,
        sounding: bool,
        frame: int,
        next_tick: int | None,
        frame_of: Callable[[float], int],
    ) -> bool:
        if not self._heard_notes:
            return False

        loop = player.loop
        if loop is not None:
            ended = player.sounding_until is not None
            return ended and not loop.random and self._last_note < loop.start_tick

        if sounding:
            if next_tick is None or next_tick - frame < QUIET_GAP_FRAMES:
                return False

            until = player.sounding_until
            if until is None or frame_of(until) >= next_tick:
                return False

        with file_values():
            return not self._foreseen().plays_more(self._notes)

    def _heard_done(self, ahead: HeardAhead) -> None:
        if ahead.done:
            self._heard_ahead = None
            self._own = ahead.found
            if ahead.loop is not None:
                self._dated_loop = ahead.loop

    def adopt_loop(
        self, player: SequencePlayer, until_tick: int | None = None
    ) -> int | None:
        if player.loop is not None:
            return until_tick

        loop = self._dated_loop
        if loop is None and player.loops.provisional:
            loop = self._provisional_loop()

        if loop is None:
            return until_tick

        if player.tick < loop.end_tick:
            end = loop.end_tick
            return end if until_tick is None else min(until_tick, end)

        player.loops.adopt(loop)
        return until_tick

    def _provisional_loop(self) -> Loop | None:
        # The audible loop found while playing ahead takes precedence over
        # a later-discovered loop of the complete sequence.
        found_on: int | None
        ahead = self._heard_ahead
        if self._known is not None:
            found, found_on = self._known.loop, self._known.found_on
        elif ahead is not None or self._own is not None:
            if ahead is not None:
                with file_values(), self._budget.spending():
                    ahead.finish()

                self._heard_done(ahead)
                if self._dated_loop is not None:
                    return self._dated_loop

            assert self._own is not None
            found, found_on = self._own
        else:
            foresight = self._foreseen()
            with file_values(), self._budget.spending():
                found = foresight.found_loop()

            found_on = foresight.found_on

        if found is None or found_on is None or found.end_tick >= found_on:
            return None

        self._dated_loop = found
        return found

    def holds_now(
        self,
        player: SequencePlayer,
        sounding: Set[int],
        looping: Looping,
        now: float,
        frame: int,
        due: Callable[[int], int | None],
        *,
        forced: bool = False,
    ) -> int | None:
        if self._pending is not None or self._held_since is not None:
            return self._settle(player, looping, frame, forced=forced)

        if not _only_held_sound(player, sounding, looping.keys(), now):
            return None

        seconds = None if forced else self._budget.left()
        first = self._first_hold(player, looping, seconds)
        if first is _UNKNOWN:
            self._pending = player.tick, frame, due(frame)
            return None

        return frame if first == player.tick else None

    def _settle(
        self, player: SequencePlayer, looping: Looping, frame: int, *, forced: bool
    ) -> int | None:
        if self._held_since is not None:
            return self._held_since

        assert self._pending is not None
        by = self._pending[2]
        forced = forced or player.loop is not None or (by is not None and frame >= by)
        self._tell(player, looping, None if forced else self._budget.left())
        return self._held_since

    def _tell(
        self,
        player: SequencePlayer,
        looping: Looping,
        seconds: float | None,
        upto: int | None = None,
    ) -> bool:
        # Play ahead past the renderer before resolving a deferred hold, so
        # the decision cannot change audio already produced.
        assert self._pending is not None
        tick, since, _ = self._pending
        foresight = self._foreseen()
        with file_values(), self._budget.spending():
            foresight.reach(player.tick if upto is None else upto)
            # A tick that strikes or releases a note changes how they go round
            if seconds is not None and foresight.strikes_on(player.tick):
                seconds = None

            if seconds is not None and not foresight.hold_known(tick, seconds):
                return False

            first = foresight.first_hold(tick)

        self._pending = None
        loop = foresight.loop
        if first == tick and not (
            loop is not None and self._settles_late(loop, looping)
        ):
            self._held_since = since

        return True

    def holding_loop(self, player: SequencePlayer, looping: Looping) -> bool | None:
        loop = player.loop
        if loop is None:
            return None

        if self._held_loop is None or self._held_loop[0] is not loop:
            held = player.held_voices
            notes = self._watch.held_notes(loop, held)
            holds = notes is not None and set(held) <= looping.keys()
            holds = holds and not self._settles_late(loop, looping)
            self._held_loop = loop, holds

        return self._held_loop[1]

    def bounds(
        self,
        player: SequencePlayer,
        sounding: Set[int],
        looping: Looping,
        now: float,
        frame: int,
        frame_of: Callable[[float], int],
    ) -> tuple[int | None, int | None]:
        if self._held_since is not None:
            return None, frame

        if self._pending is not None:
            # Foresight plays as far as the next tick that does something, up
            # to which the ticks that only count down go by, or tells first
            upto = player.tick + player.idle_ticks()
            if not self._tell(player, looping, 0.0, upto):
                return None, self._pending[2]

            if self._held_since is not None:
                return None, frame

        if not looping:
            return None, None

        others = sounding - looping.keys()
        if others:
            end = player.unheld_until
            if end > now:
                return None, frame_of(end) + 1

            if others & set(player.held_voices):
                return None, None

        # As far as the ticks that only count down go by from here, and the
        # one after them, which this step plays as it would once it's told
        upto = player.tick + player.idle_ticks() + 1
        first = self._first_hold(player, looping, self._budget.left(), upto)
        if first is _UNKNOWN:
            # Like one from this tick on, which holds_now() tells
            return None, frame

        return first, (frame if first == player.tick else None)

    def _first_hold(
        self,
        player: SequencePlayer,
        looping: Looping,
        seconds: float | None = None,
        upto: int | None = None,
    ) -> int | _Unknown | None:
        # Foresight may exhaust its time budget before knowing whether the
        # sequence only holds notes; distinguish that from no hold.
        holding = self.holding_loop(player, looping)
        if holding is not None:
            return player.tick if holding else None

        foresight = self._foreseen()
        with file_values(), self._budget.spending():
            if seconds is not None:
                # As far as the renderer's player played, as it would to tell
                foresight.reach(player.tick if upto is None else upto)
                if not foresight.hold_known(player.tick, seconds):
                    return _UNKNOWN

            first = foresight.first_hold(player.tick)

        loop = foresight.loop
        if first != player.tick or loop is None:
            return first

        if self._settles_late(loop, looping):
            return None

        return first

    def _settles_late(self, loop: Loop, looping: Looping) -> bool:
        seconds = self._frame_seconds
        notes = [(first * seconds, note) for first, note in looping.values()]
        return settles_late(loop, notes)

    def _foreseen(self) -> Foresight:
        if self._foresight is None:
            self._foresight = Foresight(self._foresee())

        return self._foresight


def settles_late(loop: Loop, notes: Iterable[tuple[float, NoteLoop]]) -> bool:
    end = loop.end_time
    return any(since + note.end <= end < since + note.settled for since, note in notes)


def _only_held_sound(player: SequencePlayer, sounding: Set[int], looping: Set[int], now: float) -> bool:
    # Other notes may already have ended according to the voice model.
    # Notes that never stop, including zero-pitch notes, still prevent a hold.
    if not looping:
        return False

    others = sounding - looping
    if not others:
        return True

    if player.unheld_until > now:
        return False

    return not others & set(player.held_voices)
