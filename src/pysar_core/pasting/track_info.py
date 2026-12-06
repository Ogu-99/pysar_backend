"""Summarize sequence tracks before mapping them to stream channels.

sequence_tracks() reports notes and instruments from the first loop pass. It measures the rendered loop and duration.
Results are cached until archive edits. Track numbers retain the sequence engine's numbering.

Drum detection uses explicit instrument kinds or several narrow key regions with distinct waves. It is a heuristic.
Reported timing excludes resampler delay. Target encoding can shift loop boundaries to fit its block alignment.
"""

import weakref
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field

from pysar_core.kind_changes.playing import extent
from pysar_core.model import SoundArchive, sources
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.history import History
from pysar_core.model.items import Bank, SequenceSound
from pysar_core.playback.renderers import renderer_for
from pysar_core.rendering import SequenceRenderer
from pysar_core.rendering.instruments import Banks
from pysar_core.sequence.commands import TRACKS
from pysar_core.sequence.events import Event, NoteOn, TrackStart
from pysar_core.sequence.languages import SeqLanguage, language_of
from pysar_core.sequence.loops import Loop
from pysar_core.sounds.banks import Program, ProgramKind

DRUM_SET_REGIONS = 4
DRUM_KEYS = 2

DRUM_KINDS = frozenset({ProgramKind.DRUM_SET, ProgramKind.NOISE})

RENDER_VOLUME = 1.0


@dataclass(frozen=True, slots=True)
class TrackInfo:
    """Playback summary for one sequence track.

    Args:
        notes: Note starts before the first loop repeat. Continued ties do not count again.
        programs: Distinct program numbers in ascending order.
        instruments: Bank and program display names. None means a referenced bank has no name.
        drums: Whether more than half the notes use detected drum instruments.
    """

    track: int
    notes: int
    programs: tuple[int, ...]
    instruments: tuple[str, ...] | None
    drums: bool


@dataclass(frozen=True, slots=True)
class SequenceTracks:
    """Track summaries and estimated rendered stream timing.

    Iteration and membership use track numbers. Equality compares every field.

    Args:
        loop: Start and end times in seconds. None means the rendered sound does not loop.
        duration: Seconds through the loop end or final audible sample.
    """

    tracks: tuple[TrackInfo, ...]
    loop: tuple[float, float] | None
    duration: float

    def __iter__(self) -> Iterator[int]:
        return (track.track for track in self.tracks)

    def __len__(self) -> int:
        return len(self.tracks)

    def __contains__(self, number: object) -> bool:
        return any(track.track == number for track in self.tracks)


@dataclass(eq=False, slots=True)
class _Kept:
    """Cached track summaries for one archive revision.

    The history is weakly referenced because an edit of the archive's own
    settings keeps the archive in its history.
    """

    history: "weakref.ref[History]"
    revision: int
    sounds: dict[int, tuple[SequenceSound, SequenceTracks]] = field(default_factory=dict)


_KEPT: "weakref.WeakKeyDictionary[SoundArchive, _Kept]" = weakref.WeakKeyDictionary()


def sequence_tracks(sound: SequenceSound, archive: SoundArchive) -> SequenceTracks:
    """Summarize track playback and rendered timing until the next archive edit.

    The cache is bypassed during an edit. RenderError propagates when the source sound cannot play.
    """
    kept = _kept(archive)
    found = None if kept is None else kept.sounds.get(id(sound))
    if found is not None and found[0] is sound:
        return found[1]

    info = _worked_out(archive, sound)
    if kept is not None:
        kept.sounds[id(sound)] = sound, info

    return info


def _kept(archive: SoundArchive) -> _Kept | None:
    history = archive.history
    if history.editing:
        return None

    kept = _KEPT.get(archive)
    if kept is None or not _describes(kept, history):
        kept = _Kept(weakref.ref(history), history.revision)
        _KEPT[archive] = kept

    return kept


def _describes(kept: _Kept, history: History) -> bool:
    return kept.history() is history and kept.revision == history.revision


def _worked_out(archive: SoundArchive, sound: SequenceSound) -> SequenceTracks:
    renderer = renderer_for(archive, sound, volume=RENDER_VOLUME)

    assert isinstance(renderer, SequenceRenderer)
    renderer.record_events()
    rendered = extent(renderer)

    events = renderer.events or []
    opened, notes = _played(events, renderer.player.loop)

    if isinstance(language_of(archive.family), SeqLanguage):
        reserved = sound.track_flags
        numbers = [n for n in range(TRACKS) if reserved >> n & 1 and n in opened]
    else:
        numbers = sorted(opened)
    drum_sets: dict[tuple[int, int], bool] = {}
    named = _named_banks(archive, sound)
    tracks = tuple(_track(named, renderer.banks, number, notes.get(number, []), drum_sets) for number in numbers)
    rate = rendered.sample_rate
    duration = rendered.sample_count / rate
    if rendered.loop is None:
        return SequenceTracks(tracks, None, duration)

    start, end = rendered.loop
    return SequenceTracks(tracks, (start / rate, end / rate), duration)


def _played(events: list[Event], loop: Loop | None) -> tuple[set[int], dict[int, list[NoteOn]]]:
    opened = set()
    notes: dict[int, list[NoteOn]] = {}
    for event in events:
        if isinstance(event, TrackStart):
            opened.add(event.track)
            continue

        first_time = loop is None or event.tick < loop.end_tick
        if isinstance(event, NoteOn) and not event.continues and first_time:
            notes.setdefault(event.track, []).append(event)

    return opened, notes


def _named_banks(archive: SoundArchive, sound: SequenceSound) -> Mapping[int, Bank | None]:
    if capabilities_of(archive).archive_banks:
        return sources.numbered_banks(archive)

    return dict(enumerate(sound.banks))


def _track(
    named: Mapping[int, Bank | None],
    banks: Banks,
    number: int,
    notes: list[NoteOn],
    drum_sets: dict[tuple[int, int], bool],
) -> TrackInfo:
    played = sorted({(note.bank, note.program) for note in notes})
    for each in played:
        if each not in drum_sets:
            drum_sets[each] = _drum_set(banks, *each)

    drum_notes = sum(drum_sets[note.bank, note.program] for note in notes)
    return TrackInfo(
        track=number,
        notes=len(notes),
        programs=tuple(sorted({program for _, program in played})),
        instruments=_instruments(named, played),
        drums=drum_notes * 2 > len(notes),
    )


def _instruments(named: Mapping[int, Bank | None], played: list[tuple[int, int]]) -> tuple[str, ...] | None:
    names = []
    for number, program in played:
        bank = named.get(number)
        if bank is None or bank.name is None:
            return None

        names.append(f"{bank.name} program {program}")

    return tuple(names)


def _drum_set(banks: Banks, number: int, program: int) -> bool:
    instruments = banks.bank(number)
    if instruments is None:
        return False

    bank = instruments.bank
    if bank.kind(program) in DRUM_KINDS:
        return True

    regions = bank.programs[program] if 0 <= program < len(bank.programs) else None
    return _shaped_like_drums(regions)


def _shaped_like_drums(program: Program | None) -> bool:
    narrow = [region for region in program or () if len(region.keys) <= DRUM_KEYS]
    waves = {velocity.instrument.wave for region in narrow for velocity in region.velocities}
    return len(narrow) >= DRUM_SET_REGIONS and len(waves) >= DRUM_SET_REGIONS
