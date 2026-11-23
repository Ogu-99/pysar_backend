"""Expose playback and editing for archive sound handles.

Sound methods use their archive's external-file lookup and undo history. Specialized handles expose sequence code or
wave and stream settings. Playback and export options follow the corresponding playback and exporting functions.
"""

from collections.abc import Collection, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, ClassVar, TypeVar

from pysar_core import importing
from pysar_core.codec.audio import Audio
from pysar_core.convert.archive import import_midi
from pysar_core.convert.encoding import Loop, SampleFormat
from pysar_core.errors import EditError, NotFoundError
from pysar_core.exporting import files as exports
from pysar_core.filesystem import FileSource, StrPath, read_file
from pysar_core.formats import markers
from pysar_core.game_audio.jaudio.info import GameSection, game_info, game_name
from pysar_core.handles.banks import Bank
from pysar_core.handles.items import ArchiveFile, Item, Player
from pysar_core.handles.waves import Wave
from pysar_core.handles.wrapping import Handle, Part, Setting, handles, register, wrap
from pysar_core.kind_changes import change_kind
from pysar_core.model import items as model_items
from pysar_core.model import sequence_files, sources, stream_regions
from pysar_core.model.external_files import ExternalFiles
from pysar_core.model.families import is_se_engine, language_of_archive
from pysar_core.model.files import SoundFile
from pysar_core.model.jaiseq_sequences import own_listing
from pysar_core.model.limits import make_room
from pysar_core.model.silencing import silence
from pysar_core.model.stream_edits import replace_stream_audio, use_stream_file
from pysar_core.model.stream_regions import Edge, KeptRegions, RegionsKept
from pysar_core.model.wave_sound_edits import replace_wave_sound_audio, replace_wave_sound_wave
from pysar_core.model.wave_sound_entries import SETTINGS as ENTRY_SETTINGS
from pysar_core.model.wave_sound_entries import entry_settings, set_entry, stored_settings
from pysar_core.pasting import SequenceTracks, new_player_name, pasteable_kinds, sequence_tracks, suggested_player
from pysar_core.playback import playing
from pysar_core.playback import previews as previews
from pysar_core.playback.options import OWN_WAY, Variation
from pysar_core.playback.sequences import performance, variation_to_midi
from pysar_core.playback.speakers import PlayingSound
from pysar_core.playback.timing import duration
from pysar_core.playback.tracks import sequence_tracks as sequence_track_numbers
from pysar_core.playback.variations import sequence_variations
from pysar_core.quality import Quality
from pysar_core.rendering.audio import DEFAULT_MAX_SECONDS, DEFAULT_TAIL_SECONDS
from pysar_core.sequence.flow import SequenceFlow
from pysar_core.sequence.game_interface import GameInterface
from pysar_core.sequence.languages import AnySequence, Language
from pysar_core.sequence.mml import Listing
from pysar_core.sequence.playing import DEFAULT_MAX_TICKS, Performance
from pysar_core.sounds.stream_regions import StreamRegion, region_labels
from pysar_core.sounds.streams import StreamTiming, StreamTrack
from pysar_core.sounds.timing import Duration

if TYPE_CHECKING:
    from pysar_core.handles.archive import Archive
    from pysar_core.handles.groups import Group, SoundSet

S = TypeVar("S", bound=model_items.Sound)
ExternalFileSource = ExternalFiles | StrPath | None


class Sound(Item[S]):
    __slots__ = ()

    kind: ClassVar[type[model_items.Sound]] = model_items.Sound
    name = Setting[str | None]()
    file = Setting[ArchiveFile | None]()
    player = Setting[Player | None]()
    volume = Setting[int]()
    player_priority = Setting[int]()
    remote_filter = Setting[int]()
    pan_mode = Setting[int]()
    pan_curve = Setting[int]()
    actor_player_id = Setting[int]()
    user_params = Setting[Sequence[int]]()
    front_bypass = Setting[bool]()
    game_switches = Setting[int]()

    @property
    def sound_3d(self) -> Part | None:
        sound_3d: Part | None = self._setting("sound_3d")
        return sound_3d

    @sound_3d.setter
    def sound_3d(self, sound_3d: model_items.Sound3D | Part | None) -> None:
        self.edit(sound_3d=sound_3d)

    @property
    def groups(self) -> "tuple[Group, ...]":
        file = self.item.file
        if file is None:
            return ()

        users = self.archive.model.users(file)
        groups = [user for user in users if isinstance(user, model_items.Group)]
        return handles(self.archive, groups)

    @property
    def sound_sets(self) -> "tuple[SoundSet, ...]":
        users = self.archive.model.users(self.item)
        holding = [user for user in users if isinstance(user, model_items.SoundSet)]
        return handles(self.archive, holding)

    def play(
        self,
        *,
        loops: int | None = 0,
        max_seconds: float | None = None,
        tail_seconds: float = DEFAULT_TAIL_SECONDS,
        directory: ExternalFileSource = None,
        tracks: Collection[int] | None = None,
        variation: Variation | None = None,
    ) -> PlayingSound:
        return playing.play(
            self.archive.model,
            self.item,
            loops=loops,
            max_seconds=max_seconds,
            tail_seconds=tail_seconds,
            directory=self._external_files(directory),
            tracks=tracks,
            variation=variation,
        )

    def render(
        self,
        *,
        loops: int = 0,
        max_seconds: float = DEFAULT_MAX_SECONDS,
        tail_seconds: float = DEFAULT_TAIL_SECONDS,
        directory: ExternalFileSource = None,
        tracks: Collection[int] | None = None,
        variation: Variation | None = None,
        part: tuple[int, int] | None = None,
    ) -> Audio:
        """Render the sound (playing.render()). part plays a stream sound's (start, end) samples alone."""
        return playing.render(
            self.archive.model,
            self.item,
            loops=loops,
            max_seconds=max_seconds,
            tail_seconds=tail_seconds,
            directory=self._external_files(directory),
            tracks=tracks,
            variation=variation,
            part=part,
        )

    def render_to_wav(
        self,
        file: BinaryIO,
        *,
        loops: int = 0,
        max_seconds: float = DEFAULT_MAX_SECONDS,
        tail_seconds: float = DEFAULT_TAIL_SECONDS,
        directory: ExternalFileSource = None,
        tracks: Collection[int] | None = None,
        variation: Variation | None = None,
    ) -> None:
        """Stream rendered audio into a seekable WAV file."""
        playing.render_to_wav(
            self.archive.model,
            self.item,
            file,
            loops=loops,
            max_seconds=max_seconds,
            tail_seconds=tail_seconds,
            directory=self._external_files(directory),
            tracks=tracks,
            variation=variation,
        )

    def preview(self, *, tracks: Collection[int] | None = None, variation: Variation | None = None) -> previews.Preview:
        """Get a cached preview with seekable playback state."""
        return self.archive.previews.preview(
            self.archive.model, self.item, directory=self.archive.external_files, tracks=tracks, variation=variation
        )

    def duration(self, *, directory: ExternalFileSource = None, variation: Variation | None = None) -> Duration:
        """Calculate playback duration without rendering samples."""
        where = self._external_files(directory)
        return duration(self.archive.model, self.item, directory=where, variation=variation)

    def game_info(self) -> list[GameSection]:
        return game_info(self.archive.model, self.item)

    @property
    def game_name(self) -> str | None:
        """Return the game-event name or None when no event mapping is known."""
        return game_name(self.archive.model, self.item)

    def export(
        self,
        to: StrPath,
        *,
        loops: int = 0,
        directory: ExternalFileSource = None,
        tracks: Collection[int] | None = None,
        variation: Variation | None = None,
        quality: Quality = Quality.CONSOLE,
        sample_format: SampleFormat | int | None = None,
    ) -> list[Path]:
        return exports.export(
            self.archive.model,
            self.item,
            to=to,
            loops=loops,
            directory=self._external_files(directory),
            tracks=tracks,
            variation=variation,
            quality=quality,
            sample_format=sample_format,
        )

    def export_tracks(
        self,
        to: StrPath,
        *,
        extension: str = ".wav",
        loops: int = 0,
        directory: ExternalFileSource = None,
        variation: Variation | None = None,
        quality: Quality = Quality.CONSOLE,
    ) -> list[Path]:
        return exports.export_tracks(
            self.archive.model,
            self.item,
            to=to,
            extension=extension,
            loops=loops,
            directory=self._external_files(directory),
            variation=variation,
            quality=quality,
        )

    def import_file(
        self,
        source: StrPath,
        *,
        loop: Loop = True,
        sample_format: SampleFormat | int | None = None,
        quality: Quality = Quality.CONSOLE,
        regions: KeptRegions | Sequence[tuple[int, int]] = KeptRegions.AUTO,
    ) -> list[str]:
        """Replace the sound's contents from a file (importing.import_file())."""
        return importing.import_file(
            self.archive.model,
            self.item,
            source,
            loop=loop,
            sample_format=sample_format,
            quality=quality,
            regions=regions,
        )

    def silence(self) -> None:
        """Make this sound play nothing as one edit. It keeps its name, ID and settings (model.silencing)."""
        silence(self.archive.model, self.item)

    def duplicate(self, name: str | None = None) -> "Sound[S]":
        """Insert a copy immediately after this sound and return its handle."""
        copy = self.archive.model.duplicate(self.item, name)
        duplicate: Sound[S] = wrap(self.archive, copy)
        return duplicate

    def change_kind(
        self,
        kind: type["Sound[Any]"],
        *,
        directory: ExternalFileSource = None,
        path: str | None = None,
        groups: Collection[Any] | None = None,
        sample_format: SampleFormat | int | None = None,
        remove_unused: bool = False,
    ) -> "Sound[Any]":
        """Replace this sound with another sound kind as one edit.

        Args:
            kind: Target handle class such as WaveSound.
            groups: Groups to load the replacement. None preserves the current groups.
        """
        new = change_kind(
            self.archive.model,
            self.item,
            kind.kind,
            directory=self._external_files(directory),
            path=path,
            groups=None if groups is None else [group.item for group in groups],
            sample_format=sample_format,
            remove_unused=remove_unused,
        )
        changed: Sound[Any] = wrap(self.archive, new)
        return changed

    def make_room(self) -> None:
        """Raise player and archive limits enough to support this sound."""
        make_room(self.archive.model, self.item)

    def suggested_player(
        self, target: "Archive", *, kind: "type[model_items.Sound] | type[Sound[Any]] | None" = None
    ) -> Player | None:
        """Choose a destination player or return None when a new player is preferable."""
        pasted = None if kind is None else model_kind(kind)
        player = suggested_player(target.model, self.item, kind=pasted)
        return None if player is None else Player(target, player)

    def new_player_name(
        self, target: "Archive", *, kind: "type[model_items.Sound] | type[Sound[Any]] | None" = None
    ) -> str:
        """Choose an unused destination player name from the sound's name or category."""
        pasted = None if kind is None else model_kind(kind)
        return new_player_name(target.model, self.item, kind=pasted)

    def pasteable_kinds(self, target: "Archive") -> list[type[model_items.Sound]]:
        """List supported destination model classes with the current kind first."""
        return pasteable_kinds(target.model, self.item)

    def _external_files(self, directory: ExternalFileSource) -> ExternalFileSource:
        return self.archive.external_files if directory is None else directory


def model_kind(kind: type[model_items.Sound] | type[Sound[Any]]) -> type[model_items.Sound]:
    if issubclass(kind, Sound):
        return kind.kind

    return kind


class SequenceSound(Sound[model_items.SequenceSound]):
    __slots__ = ()
    kind = model_items.SequenceSound
    start_offset = Setting[int]()
    banks = Setting[Sequence[Bank | None]]()
    track_flags = Setting[int]()
    channel_priority = Setting[int]()
    release_priority_fix = Setting[bool]()
    audible_switches = Setting[int]()
    chord_table = Setting[int | None]()

    @property
    def sequence(self) -> AnySequence:
        sequence, _ = sources.code_of(self.archive.model, self.item)
        return sequence

    @property
    def se_engine(self) -> bool:
        """Identify JAudio1's shared sound-effect engine sequence.

        Its tracks wait for game requests. It has no standalone duration or variations.
        """
        return is_se_engine(self.archive.model, self.item)

    @property
    def _language(self) -> Language[Any]:
        return language_of_archive(self.archive.model)

    @property
    def mml(self) -> str:
        """Read this sound's sequence as MML.

        JAudio sound effects expose only their own code from the shared sequence file.
        """
        return self.listing().text

    @property
    def start(self) -> str | None:
        """Return the start label or None when the start offset has no label."""
        return sequence_files.sequence_start(self.item, self.archive.model)

    @property
    def labels(self) -> list[str]:
        return list(self.sequence.labels)

    def listing(self) -> Listing:
        """Return this sound's MML with command-to-line mappings."""
        return own_listing(self.archive.model, self.item)

    def set_mml(self, text: str, *, start: str | None = None) -> None:
        """Replace this sound's sequence code as one edit.

        Shared sequence files are copied before replacement. None for start retains the current entry label.
        """
        model = self.archive.model
        sequence = sequence_files.mml_sequence(model, text)
        sequence_files.replace_sequence(model, self.item, sequence, start or self.start)

    def set_start(self, label: str) -> None:
        sequence_files.set_sequence_start(self.archive.model, self.item, label)

    def sequence_tracks(self) -> SequenceTracks:
        """Describe played sequence tracks and their loop alignment for stream conversion."""
        return sequence_tracks(self.item, self.archive.model)

    def track_numbers(self) -> list[int]:
        return sequence_track_numbers(self.archive.model, self.item)

    def variations(self) -> list[Variation]:
        if self.se_engine:
            return []

        return sequence_variations(self.archive.model, self.item)

    def performance(
        self, *, variation: Variation = OWN_WAY, loops: int = 0, max_ticks: int = DEFAULT_MAX_TICKS
    ) -> Performance:
        """Simulate note events and loop timing without rendering audio."""
        return performance(self.archive.model, self.item, variation=variation, loops=loops, max_ticks=max_ticks)

    def flow(self) -> SequenceFlow:
        sequence, start = sources.code_of(self.archive.model, self.item)
        return self._language.flow_of(sequence, start)

    def game_interface(self) -> GameInterface:
        sequence, start = sources.code_of(self.archive.model, self.item)
        return self._language.game_interface(sequence, start)

    def to_midi(self, *, variation: Variation = OWN_WAY, max_ticks: int = DEFAULT_MAX_TICKS) -> bytes:
        model = self.archive.model
        return variation_to_midi(model, self.item, variation, max_ticks=max_ticks)

    def import_midi(self, midi: FileSource) -> None:
        data, _ = read_file(midi)
        import_midi(self.archive.model, self.item, data)

    def use_file(self, file: FileSource, *, start: str | None = None) -> None:
        """Replace the sequence file used by this sound.

        Other sounds retain the original shared file. None for start selects the new file's first label.
        """
        read, _ = read_file(file)
        sequence_files.play_sequence_file(self.archive.model, self.item, read, start)


class WaveSound(Sound[model_items.WaveSound]):
    __slots__ = ()
    kind = model_items.WaveSound
    index = Setting[int]()
    track_count = Setting[int]()
    channel_priority = Setting[int]()
    release_priority_fix = Setting[bool]()
    archive_sends = Setting[Sequence[int]]()

    @property
    def entry(self) -> "Entry":
        file = self.item.file
        if file is None:
            raise EditError(f"no wave sound data for {model_items.describe(self.item)}")

        return Entry(self.archive, file, self.item.index)

    @property
    def wave(self) -> Wave:
        wave_archive, index = sources.wave_of(self.archive.model, self.item)
        return Wave(self.archive, wave_archive, index)

    def replace_audio(
        self,
        source: Audio | FileSource,
        *,
        loop: Loop = True,
        sample_format: SampleFormat | int | None = None,
        quality: Quality = Quality.CONSOLE,
    ) -> None:
        """Replace the wave sound's audio through the archive's undo history."""
        replace_wave_sound_audio(
            self.archive.model, self.item, source, loop=loop, sample_format=sample_format, quality=quality
        )

    def use_file(self, wave: FileSource) -> None:
        data, _ = read_file(wave)
        replace_wave_sound_wave(self.archive.model, self.item, data)


class StreamSound(Sound[model_items.StreamSound]):
    __slots__ = ()
    kind = model_items.StreamSound
    channel_count = Setting[int]()
    track_flags = Setting[int]()
    start_position = Setting[int]()
    pitch = Setting[float]()
    main_send = Setting[int]()
    fx_sends = Setting[Sequence[int]]()
    prefetch = Setting[ArchiveFile | None]()
    file_type = Setting[model_items.StreamFileType]()
    loop = Setting[tuple[int, int] | None]()
    end = Setting[int | None]()
    decode_mode = Setting[int]()
    force_stereo = Setting[bool]()
    channel_control = Setting[int | None]()

    @property
    def tracks(self) -> tuple[Part, ...] | None:
        """Return archive track overrides or None to use the stream file's tracks."""
        tracks: tuple[Part, ...] | None = self._setting("tracks")
        return tracks

    @tracks.setter
    def tracks(self, tracks: Sequence[model_items.StreamSoundTrack | Part] | None) -> None:
        self.edit(tracks=tracks)

    def stream_tracks(self, *, directory: ExternalFileSource = None) -> list[StreamTrack]:
        model = self.archive.model
        return sources.stream_tracks(model, self.item, self._external_files(directory))

    def timing(self, *, directory: ExternalFileSource = None) -> StreamTiming:
        model = self.archive.model
        return sources.stream_timing(model, self.item, self._external_files(directory))

    def use_file(self, path: str, *, directory: ExternalFileSource = None) -> None:
        """Use an existing stream path relative to the archive."""
        model = self.archive.model
        use_stream_file(model, self.item, path, directory=self._external_files(directory))

    def replace_audio(
        self,
        source: Audio | FileSource,
        *,
        loop: Loop = True,
        sample_format: SampleFormat | int | None = None,
        quality: Quality = Quality.CONSOLE,
        regions: KeptRegions | Sequence[tuple[int, int]] = KeptRegions.AUTO,
    ) -> RegionsKept | None:
        """Replace stream audio. Sounds sharing this file also use the replacement.

        Args:
            regions: What happens to the old regions (model.stream_regions.KeptRegions), or new (start, end) ranges.

        Returns:
            What was kept of the old regions. None when there were none.
        """
        return replace_stream_audio(
            self.archive.model,
            self.item,
            source,
            loop=loop,
            sample_format=sample_format,
            quality=quality,
            regions=regions,
        )

    def regions(self, *, directory: ExternalFileSource = None) -> list[StreamRegion]:
        """Return the stream's regions, numbered from 0 like the game numbers them. Other formats give none."""
        return stream_regions.regions_of(self.archive.model, self.item, self._external_files(directory))

    @property
    def can_have_regions(self) -> bool:
        """Whether the stream file's format version can hold regions."""
        return stream_regions.can_have_regions(self.archive.model, self.item)

    def set_regions(
        self, ranges: Sequence[tuple[int, int]], *, names: Sequence[str] | None = None
    ) -> list[StreamRegion]:
        """Replace the regions with (start, end) sample ranges. Returns them as stored, snapped into the stream.

        Args:
            names: A name for each range, where the game looks regions up by name. None keeps the names by number.
        """
        return stream_regions.set_regions(self.archive.model, self.item, ranges, names=names)

    def rename_region(self, index: int, name: str) -> list[StreamRegion]:
        """Name a region of a Switch stream. An empty name takes the name away."""
        return stream_regions.rename_region(self.archive.model, self.item, index, name)

    @property
    def names_regions(self) -> bool:
        """Whether the game looks this stream's regions up by name."""
        return stream_regions.names_regions(self.archive.model)

    def split_region(self, sample: int) -> list[StreamRegion]:
        return stream_regions.split_region(self.archive.model, self.item, sample)

    def merge_regions(self, index: int) -> list[StreamRegion]:
        """Merge region index with the next one."""
        return stream_regions.merge_regions(self.archive.model, self.item, index)

    def delete_region(self, index: int) -> list[StreamRegion]:
        return stream_regions.delete_region(self.archive.model, self.item, index)

    def move_region_boundary(self, index: int, edge: Edge, sample: int) -> list[StreamRegion]:
        """Move a region's start or end. A touching neighbor moves along."""
        return stream_regions.move_boundary(self.archive.model, self.item, index, edge, sample)

    def regions_from_file(self, source: StrPath) -> list[StreamRegion]:
        """Replace the regions with a WAV file's markers or an Audacity label file's labels."""
        return stream_regions.regions_from_file(self.archive.model, self.item, source)

    def export_regions(self, to: StrPath) -> Path:
        """Write the regions as an Audacity label file, in seconds. Named regions have their names as labels."""
        regions = self.regions()
        path = Path(to)
        spans = [(each.start_seconds, each.end_seconds) for each in regions]
        path.write_text(markers.label_text(spans, region_labels(regions)), "utf-8")
        return path

    def render_region(self, index: int, *, loops: int = 0, directory: ExternalFileSource = None) -> Audio:
        """Render one region alone. Loop passes repeat it."""
        regions = self.regions(directory=directory)
        if not 0 <= index < len(regions):
            raise NotFoundError(f"{model_items.describe(self.item)} has no region {index}, it has {len(regions)}")

        region = regions[index]
        return self.render_part(region.start, region.end, loops=loops, directory=directory)

    def render_part(self, start: int, end: int, *, loops: int = 0, directory: ExternalFileSource = None) -> Audio:
        """Render the stream's samples from start to end alone. Loop passes repeat them."""
        return self.render(loops=loops, directory=directory, part=(start, end))


class Entry(Handle):
    """Address a wave-sound entry by file and index.

    Settings use shared names across platforms. Assignments create archive edits. The handle does not track an entry if
    its position changes within the file.
    """

    __slots__ = ("_index",)
    pitch = Setting[float]()
    pan = Setting[int]()
    surround_pan = Setting[int]()
    volume = Setting[int]()
    original_key = Setting[int]()
    attack = Setting[int]()
    decay = Setting[int]()
    sustain = Setting[int]()
    hold = Setting[int]()
    release = Setting[int]()

    def __init__(self, archive: "Archive", file: SoundFile, index: int) -> None:
        super().__init__(archive, file)
        object.__setattr__(self, "_index", index)

    def settings(self) -> dict[str, Any]:
        return entry_settings(self._target, self._index)

    def stored(self) -> tuple[str, ...]:
        """List settings stored by this file version. Other settings use fixed game defaults."""
        return stored_settings(self._target)

    def edit(self, **values: Any) -> None:
        set_entry(self.archive.model, self._target, self._index, **values)

    def _setting(self, name: str) -> Any:
        if name not in ENTRY_SETTINGS:
            raise AttributeError(f"wave sound entry has no setting {name!r}")

        return self.settings()[name]

    def __dir__(self) -> list[str]:
        return sorted({*object.__dir__(self), *ENTRY_SETTINGS})

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Entry):
            return False

        return other._target is self._target and other._index == self._index

    def __hash__(self) -> int:
        return hash((id(self._target), self._index))

    def __repr__(self) -> str:
        return f"<Entry {self._index} of wave sound data>"


register(model_items.SequenceSound, SequenceSound)
register(model_items.WaveSound, WaveSound)
register(model_items.StreamSound, StreamSound)
