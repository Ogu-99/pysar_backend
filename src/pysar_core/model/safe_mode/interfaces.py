"""Describe playback features that game code can access.

Safe mode snapshots sequence labels and variables together with playable tracks and bank notes. A stream keeps its
number of regions and the names of named ones, which Switch games look them up by. Wave and entry indices also remain
stable because external files may reference them. lost() reports a contract removed by an edit.
"""

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from pysar_core.errors import PysarCoreError
from pysar_core.formats import FileKind
from pysar_core.model import bank_edits, sequence_files, sources, wave_contents
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.edit_checks import contains
from pysar_core.model.families import language_of_archive
from pysar_core.model.files import SoundFile, StoredFile, WaveArchive
from pysar_core.model.items import Bank, SequenceSound, Sound, StreamFileType, StreamSound, describe
from pysar_core.sequence.game_interface import GameInterface, listed
from pysar_core.sounds import stream_regions

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

Subject = SequenceSound | StreamSound | Bank | WaveArchive | SoundFile


@dataclass(frozen=True, slots=True)
class SequenceUse:
    """Sequence entry and playback features visible to game code.

    label is None for an unlabeled entry. game is None when sequence analysis fails. track_flags limits the tracks
    the sequence player can open.
    """

    label: str | None
    start_offset: int
    track_flags: int
    game: GameInterface | None


@dataclass(frozen=True, slots=True)
class _SequenceSoundUse:
    subject: SequenceSound
    before: SequenceUse

    def lost(self, archive: "SoundArchive") -> str | None:
        return _sequence_lost(archive, self.subject, self.before)


@dataclass(frozen=True, slots=True)
class RegionUse:
    """How many regions a stream has and the names of the named ones."""

    count: int
    names: frozenset[str]


@dataclass(frozen=True, slots=True)
class _StreamSoundUse:
    subject: StreamSound
    tracks: int
    regions: RegionUse | None

    def lost(self, archive: "SoundArchive") -> str | None:
        return _stream_lost(archive, self.subject, self.tracks, self.regions)


@dataclass(frozen=True, slots=True)
class _BankUse:
    subject: Bank
    notes: bank_edits.GameNotes

    def lost(self, archive: "SoundArchive") -> str | None:
        number = bank_edits.program_without(self.subject, self.notes)
        if number is None:
            return None

        what = f"program {number} of {describe(self.subject)}"
        return f"{what} must keep playing the original game notes"


@dataclass(frozen=True, slots=True)
class _PartsUse:
    subject: WaveArchive | SoundFile
    parts: frozenset[int]

    def lost(self, archive: "SoundArchive") -> str | None:
        return _parts_lost(archive, self.subject, self.parts)


# Unreadable original data provides no contract that safe mode can enforce.
Use = _SequenceSoundUse | _StreamSoundUse | _BankUse | _PartsUse | None


def subjects_of(archive: "SoundArchive", file: StoredFile) -> list[Subject]:
    """Find sounds and bank programs affected by changes to this file."""
    subjects: list[Subject] = [
        sound for sound in archive.sounds if isinstance(sound, SequenceSound | StreamSound) and sound.file is file
    ]
    subjects += [bank for bank in archive.banks if bank.file is file]
    if isinstance(file, WaveArchive | SoundFile) and _numbers_parts(file):
        subjects.append(file)

    return subjects


def _numbers_parts(file: WaveArchive | SoundFile) -> bool:
    return isinstance(file, WaveArchive) or file.kind is FileKind.WAVE_SOUND


def use_of(archive: "SoundArchive", subject: Subject) -> Use:
    """Snapshot the protected playback contract. Return None if it cannot be read."""
    try:
        if isinstance(subject, SequenceSound):
            return _SequenceSoundUse(subject, sequence_use(archive, subject))

        if isinstance(subject, StreamSound):
            tracks = stream_use(archive, subject)
            return None if tracks is None else _StreamSoundUse(subject, tracks, regions_used(archive, subject))

        if isinstance(subject, Bank):
            return _BankUse(subject, bank_edits.game_notes(archive, subject))

        if isinstance(subject, WaveArchive):
            return _PartsUse(subject, wave_contents.game_waves(archive, subject))

        return _PartsUse(subject, wave_contents.game_entries(archive, subject))
    except PysarCoreError:
        return None


def lost(archive: "SoundArchive", use: Use) -> str | None:
    """Describe a removed contract or return None. Removed and added subjects are ignored."""
    if use is None or not _games(archive, use.subject):
        return None

    return use.lost(archive)


def sequence_use(archive: "SoundArchive", sound: SequenceSound) -> SequenceUse:
    """Inspect the entry label and game interface within the sound's reserved tracks."""
    label = None
    try:
        if capabilities_of(archive).labeled_starts:
            label = sequence_files.sequence_start(sound, archive)
    except PysarCoreError:
        label = None

    offset, flags = sound.start_offset, sound.track_flags
    try:
        sequence, start, places = sources.placed_code_of(archive, sound)
        language = language_of_archive(archive)
        game = language.game_interface(sequence, start, places)
    except PysarCoreError:
        return SequenceUse(label, offset, flags, None)

    return SequenceUse(label, offset, flags, replace(game, tracks=game.reserved(flags)))


def stream_use(archive: "SoundArchive", sound: StreamSound) -> int | None:
    """Return the playable track count or None when stream data is unavailable."""
    try:
        return len(sources.stream_tracks(archive, sound, None))
    except (PysarCoreError, OSError):
        return None


def region_use(archive: "SoundArchive", sound: StreamSound) -> int | None:
    """Return how many regions the sound's stream has. None when they can't be read."""
    used = regions_used(archive, sound)
    return None if used is None else used.count


def regions_used(archive: "SoundArchive", sound: StreamSound) -> RegionUse | None:
    """Return the regions of the sound's stream that game code can reach. None when they can't be read."""
    plays_stream = sound.file is not None and sound.file_type is StreamFileType.STREAM
    if archive.family not in stream_regions.REGION_FAMILIES or not plays_stream:
        return RegionUse(0, frozenset())

    try:
        regions = stream_regions.stream_regions(sources.file_data(archive, sound, None))
    except (PysarCoreError, OSError):
        return None

    return RegionUse(len(regions), frozenset(region.name for region in regions if region.name))


def kind_change_refusal(archive: "SoundArchive", sound: Sound) -> str | None:
    """Explain why the game needs this sound kind or return None.

    Unreadable sequences prevent kind changes because their game-facing features cannot be checked.
    """
    what = describe(sound)
    uses: list[str] = []
    if isinstance(sound, SequenceSound):
        game = sequence_use(archive, sound).game
        if game is None:
            return f"can't change the kind of {what}, whose sequence can't be read"

        uses = _used(game)
    elif isinstance(sound, StreamSound):
        count = stream_use(archive, sound)
        if count is not None and count > 1:
            uses = [f"its {count} tracks"]
        regions = region_use(archive, sound)
        if regions:
            uses.append(f"its {regions} regions" if regions > 1 else "its region")

    if not uses:
        return None

    return f"can't change the kind of {what}, since the game can use {listed(uses)}"


def _used(game: GameInterface) -> list[str]:
    uses = []
    if len(game.tracks) > 1:
        uses.append(game.tracks_text(game.tracks))

    if variables := game.reads | game.writes:
        uses.append(game.values_text(variables))

    if game.calls_game:
        uses.append(game.CALL)

    return uses


def _sequence_lost(archive: "SoundArchive", sound: SequenceSound, before: SequenceUse) -> str | None:
    what = describe(sound)
    after = sequence_use(archive, sound)
    taken = None
    if before.game is not None and after.game is not None:
        taken = after.game.lost_from(before.game)

    if before.label is not None and after.label != before.label:
        # Reserved-track changes can invalidate a label match without moving the entry offset.
        retracked = after.start_offset == before.start_offset and after.track_flags != before.track_flags
        if not retracked:
            return f"can't make {what} start elsewhere than at {before.label!r}"

        if not taken:
            return f"can't make {what} reserve other tracks than its label {before.label!r} does"

    if before.game is None:
        return None

    if after.game is None:
        return f"can't make {what} play a sequence that can't be read"

    if not taken:
        return None

    return f"can't change {what} so that it stops {listed(taken)}"


def _stream_lost(archive: "SoundArchive", sound: StreamSound, before: int, regions: RegionUse | None) -> str | None:
    what = describe(sound)
    after = stream_use(archive, sound)
    if after is not None and after < before:
        return f"can't make {what} play {after} tracks instead of {before}"

    now = regions_used(archive, sound)
    if regions is None or now is None:
        return None

    # The game picks regions by number. Moving their starts and ends keeps what each number plays.
    if now.count != regions.count:
        counted = f"{now.count} region" if now.count == 1 else f"{now.count} regions"
        return f"can't give {what} {counted} instead of {regions.count}. The game picks them by number"

    gone = sorted(regions.names - now.names)
    if gone:
        return f"can't rename or remove region {gone[0]!r} of {what}. The game finds regions by name"

    return None


def _parts_lost(archive: "SoundArchive", subject: WaveArchive | SoundFile, before: frozenset[int]) -> str | None:
    what = "wave" if isinstance(subject, WaveArchive) else "entry"
    try:
        if isinstance(subject, WaveArchive):
            after = wave_contents.game_waves(archive, subject)
        else:
            after = wave_contents.game_entries(archive, subject)
    except PysarCoreError:
        after = frozenset()

    gone = before - after
    if not gone:
        return None

    where = f"{what} {max(gone)} of {describe(subject)}"
    return f"cannot move or remove original {where}"


def _games(archive: "SoundArchive", subject: Subject) -> bool:
    if isinstance(subject, Sound):
        return contains(archive.sounds, subject) and not _added(archive, subject)

    if isinstance(subject, Bank):
        return contains(archive.banks, subject) and not _added(archive, subject)

    return not _added(archive, subject)


def _added(archive: "SoundArchive", item: object) -> bool:
    return archive.provenance.added(item)
