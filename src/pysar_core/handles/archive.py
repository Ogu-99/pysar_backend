"""Expose archive editing and file operations through item handles.

Archive wraps a SoundArchive and resolves external files for playback and import. Its collections return handles
whose edits participate in the model's undo history. Use open_archive() to load an archive from disk.
"""

from collections.abc import Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, overload

from pysar_core.convert.encoding import SampleFormat, sample_formats
from pysar_core.errors import ArgumentError, EditError, NotFoundError, PysarCoreError, UnsupportedError
from pysar_core.exporting.dump import Cancel, Cancelled, DumpReport, Progress, dump, export_sounds
from pysar_core.filesystem import ContainedPath, StrPath
from pysar_core.formats.support import Target
from pysar_core.game_audio.jaudio.info import GameSection, archive_info, loaded_info
from pysar_core.handles.banks import Bank
from pysar_core.handles.collections import Banks, Files, Groups, Players, Sounds, SoundSets, WaveArchives
from pysar_core.handles.groups import Group
from pysar_core.handles.items import Item, Player
from pysar_core.handles.sounds import Sound, model_kind
from pysar_core.handles.wrapping import Part, unwrap, wrap
from pysar_core.model import cleanup, diagnosis, sequence_files
from pysar_core.model import items as model_items
from pysar_core.model.archive import SoundArchive
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.external_files import ExternalFiles
from pysar_core.model.families import language_of_archive
from pysar_core.model.findings import Change, Finding
from pysar_core.model.history import History
from pysar_core.model.jaudio2 import memory as jaudio2_memory
from pysar_core.model.nitro.memory import memory_growth
from pysar_core.model.players import add_player
from pysar_core.model.transfer import copy_items
from pysar_core.model.validation import Problem, validate
from pysar_core.pasting import Fidelity, Pasted, paste_sound, pasted_sample_formats, suggested_players
from pysar_core.platform import Family, Platform
from pysar_core.playback.previews import PreviewCache
from pysar_core.playback.timing import duration
from pysar_core.quality import Quality
from pysar_core.sequence.flow import SequenceFlow, by_lines
from pysar_core.sequence.languages import AnySequence
from pysar_core.sequence.mml import Vocabulary
from pysar_core.sounds.timing import Duration
from pysar_core.versions import Version


class Archive:
    """Wrap an editable model with typed item collections and external-file lookup."""

    def __init__(self, model: SoundArchive, previews: PreviewCache | None = None) -> None:
        self.model = model
        self._previews = previews

    @property
    def platform(self) -> Platform:
        return self.model.platform

    @property
    def family(self) -> Family:
        return self.model.family

    @property
    def version(self) -> Version:
        return self.model.version

    @property
    def target(self) -> Target:
        return self.model.target

    @property
    def path(self) -> Path | None:
        return self.model.path

    @property
    def opened_from(self) -> ContainedPath | None:
        return self.model.opened_from

    def __repr__(self) -> str:
        where = "in memory"
        if self.path is not None:
            where = self.path.name
        elif self.opened_from is not None:
            where = f"{self.opened_from.container.name}: {self.opened_from.name}"

        return f"<Archive {where}, {self.platform.value}>"

    @property
    def sounds(self) -> Sounds:
        return Sounds(self, "sounds")

    @property
    def banks(self) -> Banks:
        return Banks(self, "banks")

    @property
    def players(self) -> Players:
        return Players(self, "players")

    @property
    def groups(self) -> Groups:
        return Groups(self, "groups")

    @property
    def sound_sets(self) -> SoundSets:
        return SoundSets(self, "sound_sets")

    @property
    def wave_archives(self) -> WaveArchives:
        return WaveArchives(self, "wave_archives")

    @property
    def files(self) -> Files:
        return Files(self, "files")

    @property
    def limits(self) -> Part:
        return Part(self, self.model.limits)

    @overload
    def __getitem__(self, key: int) -> Sound[Any]: ...

    @overload
    def __getitem__(self, key: str) -> Any: ...

    def __getitem__(self, key: str | int) -> Any:
        """Find a sound by numeric ID or any named item by name.

        Use a typed collection such as sounds when the result's handle type matters.
        """
        if isinstance(key, int):
            return self.sounds[key]

        found = self.model.named(key)
        if found is None:
            raise NotFoundError(f"archive has no item named {key!r}")

        return wrap(self, found)

    def sound(self, name: str) -> Sound[Any] | None:
        """Find a sound by name. Return None when it is absent."""
        found = self.model.sound(name)
        sound: Sound[Any] | None = None if found is None else wrap(self, found)
        return sound

    def bank(self, name: str) -> Bank | None:
        """Find a bank by name. Return None when it is absent."""
        found = self.model.bank(name)
        return None if found is None else Bank(self, found)

    def player(self, name: str) -> Player | None:
        """Find a player by name. Return None when it is absent."""
        found = self.model.player(name)
        return None if found is None else Player(self, found)

    def group(self, name: str) -> Group | None:
        """Find a group by name. Return None when it is absent."""
        found = self.model.group(name)
        return None if found is None else Group(self, found)

    @property
    def history(self) -> History:
        return self.model.history

    def edit(self, description: str) -> AbstractContextManager[None]:
        """Group changes in a with block into one undoable edit."""
        return self.model.history.edit(description)

    def undo(self) -> str | None:
        return self.model.history.undo()

    def redo(self) -> str | None:
        return self.model.history.redo()

    @property
    def safe_mode(self) -> bool:
        return self.model.safe_mode

    @safe_mode.setter
    def safe_mode(self, on: bool) -> None:
        self.model.safe_mode = on

    def safely(self) -> AbstractContextManager[None]:
        return self.model.safely()

    @property
    def names_left_out(self) -> bool:
        """Omit item names when saving formats that support it.

        Files loaded without names receive generated names. Changing this setting is undoable. Safe mode can reject it.
        """
        return self.model.names_left_out

    @names_left_out.setter
    def names_left_out(self, left_out: bool) -> None:
        if left_out and not capabilities_of(self.model).names_left_out:
            raise UnsupportedError(f"cannot omit item names from {self.platform.value!r} archives")

        self.model.set(self.model, names_left_out=left_out)

    def save(self, path: StrPath | None = None) -> None:
        """Save to the supplied path or the model's current path.

        JAudio saves write changed companion files beside the destination. Unchanged companions remain available through
        the original search folders. Saving a contained archive requires an explicit standalone destination.

        An Alto collection saves its changed files into a mod folder (game_audio.alto.mods.save_mod()). path is the
        mod's root. None uses the mod of the last save. A BWAV or BARS opened on its own outside a game saves to its
        own file instead (game_audio.alto.standalone).
        """
        if self.family is Family.ALTO:
            from pysar_core.game_audio.alto.standalone import save

            save(self.model, path)
            return

        destination = path if path is not None else self.model.path
        if destination is None and self.opened_from is not None:
            raise EditError(
                f"archive is inside {str(self.opened_from.container)!r}. Pass a standalone destination path"
            )

        if destination is None:
            raise EditError("archive has no destination path. Pass a path to save()")

        self.model.save(destination)

    def to_bytes(self) -> bytes:
        return self.model.to_bytes()

    def retarget(self, target: Target) -> None:
        """Change output format versions as one undoable edit."""
        self.model.set_target(target)

    def game_info(self) -> list[GameSection]:
        return archive_info(self.model)

    def loaded_info(self) -> list[GameSection]:
        return loaded_info(self.model)

    def problems(self) -> list[Problem]:
        return validate(self.model)

    def diagnose(self, reference: "Archive | SoundArchive | None" = None) -> list[Finding]:
        """List the archive's defects with the best fix for each, including those found while opening.

        Args:
            reference: An earlier good copy of the archive, like the game's original. Lost values it holds get fixes.
        """
        return diagnosis.diagnose(self.model, _model_of(reference))

    def repair(
        self, findings: list[Finding] | None = None, reference: "Archive | SoundArchive | None" = None
    ) -> list[Change]:
        """Apply fixes from diagnose() as one undoable edit named like "Repair 4 problems".

        Args:
            findings: None applies every certain and reference fix. Guesses apply only when listed here.
            reference: The reference archive diagnose() was given. Needed when findings is None.

        Raises:
            ArgumentError: If a finding has no fix.
            ProtectedError: If safe mode is on and a fix is a guess.
        """
        return diagnosis.repair(self.model, findings, _model_of(reference))

    def memory_growth(self) -> Part:
        """Compare current storage sizes with the sizes recorded on load.

        DS reports include archive tables and loaded files. JAudio2 reports include AW files and sequences.
        Other families and newly created archives return empty reports.
        """
        if self.model.family is Family.JAUDIO2:
            return Part(self, jaudio2_memory.memory_growth(self.model))

        return Part(self, memory_growth(self.model))

    def unstorable_settings(self) -> list[tuple[Any, str]]:
        found = self.model.unstorable_settings()
        return [(wrap(self, item), name) for item, name in found]

    def unused(self) -> Part:
        return Part(self, cleanup.find_unused(self.model))

    def remove_unused(self) -> Part:
        """Remove unreferenced items as one edit and return the removed items."""
        return Part(self, cleanup.remove_unused(self.model))

    def paste(
        self,
        sound: Sound[Any],
        *,
        player: Player | None = None,
        groups: Sequence[Item[Any]] = (),
        index: int | None = None,
        sample_format: SampleFormat | int | None = None,
        fidelity: Fidelity = Fidelity.SEMANTIC,
        kind: type[model_items.Sound] | type[Sound[Any]] | None = None,
        stream_tracks: Sequence[Sequence[int]] | None = None,
    ) -> Pasted[Sound[Any]]:
        """Copy a sound and its required resources into this archive.

        Args:
            player: Destination player from this archive. None uses automatic selection.
            groups: Destination groups from this archive.
            kind: Desired model or handle sound class. None preserves the original kind.
            stream_tracks: Sequence track numbers assigned to each rendered stream track.

        Returns:
            The new sound handle and notes about conversion differences.
        """
        self._require_own(list(groups) if player is None else [*groups, player])
        pasted = paste_sound(
            sound.archive.model,
            sound.item,
            self.model,
            player=unwrap(player),
            groups=[group.item for group in groups],
            index=index,
            directory=sound.archive.external_files,
            sample_format=sample_format,
            fidelity=fidelity,
            kind=None if kind is None else model_kind(kind),
            stream_tracks=stream_tracks,
        )
        return Pasted(wrap(self, pasted.sound), pasted.notes)

    def add_player(
        self, name: str, *, like: Player | None = None, kind: type[model_items.Sound] | type[Sound[Any]] | None = None
    ) -> Player:
        """Create a player using defaults or another player's settings.

        The source player may belong to another platform. Only settings supported by the destination are copied.
        The operation creates one undoable edit.
        """
        wanted = None if kind is None else model_kind(kind)
        player = add_player(self.model, name, like=unwrap(like), kind=wanted)
        return Player(self, player)

    def suggested_players(
        self,
        sounds: Sequence[Sound[Any]],
        *,
        kinds: Sequence[type[model_items.Sound] | type[Sound[Any]] | None] | None = None,
    ) -> list[Player | None]:
        """Choose a destination player for each source sound.

        Args:
            kinds: Desired sound kind for each source. None preserves the source kinds.
        """
        wanted = None if kinds is None else [_kind_or_none(each) for each in kinds]
        found = suggested_players(self.model, [sound.item for sound in sounds], kinds=wanted)
        return [None if each is None else Player(self, each) for each in found]

    def sample_formats(
        self, kind: type[model_items.Sound] | type[Sound[Any]] | None = None
    ) -> tuple[SampleFormat, ...]:
        """List supported audio encodings with the default first."""
        if kind is None:
            return sample_formats(self.family)

        return pasted_sample_formats(self.model, model_kind(kind))

    def copy(
        self,
        items: Sequence[Item[Any]],
        *,
        groups: Sequence[Item[Any]] = (),
        players: Mapping[Player, Player] | None = None,
    ) -> list[Item[Any]]:
        """Copy items and their dependencies from one archive on the same platform.

        Args:
            groups: Destination groups owned by this archive.
            players: Source players mapped to their destination replacements.
        """
        source = items[0].archive if items else self
        if any(item.archive.model is not source.model for item in items):
            raise ArgumentError("cannot copy items from multiple source archives in one call")

        self._require_own(groups)
        mapped = None if players is None else {old.item: new.item for old, new in players.items()}
        copied = copy_items(
            source.model,
            [item.item for item in items],
            self.model,
            groups=[group.item for group in groups],
            players=mapped,
            directory=source.external_files,
        )
        return [wrap(self, item) for item in copied]

    def read_mml(self, text: str) -> AnySequence:
        return sequence_files.mml_sequence(self.model, text)

    def mml_mistakes(self, text: str) -> list[tuple[int, str]]:
        return sequence_files.mml_mistakes(self.model, text)

    def mml_flow(self, text: str, label: str) -> SequenceFlow:
        """Report MML control flow using source line numbers."""
        language = language_of_archive(self.model)
        read = language.read_listing(text)
        return by_lines(language.flow_of(read.sequence, label), read.lines)

    @property
    def mml_vocabulary(self) -> Vocabulary:
        return language_of_archive(self.model).vocabulary()

    @property
    def external_files(self) -> ExternalFiles:
        """Build a lookup using archive folders and explicitly selected external files."""
        return self.model.external_files

    def look_in(self, folder: StrPath) -> None:
        self.model.search_folders.append(Path(folder))

    def stop_looking_in(self, folder: StrPath) -> None:
        self.model.search_folders.remove(Path(folder))

    def pick(self, stored_path: str, file: StrPath) -> None:
        """Resolve one stored external path to the supplied filesystem path."""
        self.model.picked_files[stored_path] = Path(file)

    def missing_files(self) -> list[str]:
        """List unresolved external paths whose contents are not already loaded."""
        where = self.external_files
        stored = [*self.model.files, *self.model.wave_archives]
        paths = [file.external_path for file in stored if file.is_external and file.is_empty]
        return [path for path in paths if path is not None and where.find(path) is None]

    @property
    def previews(self) -> PreviewCache:
        if self._previews is None:
            self._previews = PreviewCache()

        return self._previews

    def prerender(self, sounds: Iterable[Sound[Any]]) -> None:
        """Start rendering sound beginnings in the shared preview cache."""
        played = [sound.item for sound in sounds]
        self.previews.prerender(self.model, played, directory=self.external_files)

    def durations(
        self,
        sounds: Iterable[Sound[Any]] | None = None,
        *,
        progress: Progress | None = None,
        cancel: Cancel | None = None,
    ) -> list[Duration | None]:
        """Compute durations for selected sounds or every sound.

        Unplayable sounds produce None. The progress callback runs once per sound and once at completion.
        Cancellation raises Cancelled before the next sound starts.
        """
        chosen = self.model.sounds if sounds is None else [each.item for each in sounds]
        where = self.external_files
        found: list[Duration | None] = []
        for done, sound in enumerate(chosen):
            if cancel is not None and cancel.is_set():
                raise Cancelled(f"duration calculation cancelled before sound {done} of {len(chosen)}")

            if progress is not None:
                progress(done, len(chosen), sound.name or "")

            found.append(self._duration(sound, where))

        if progress is not None:
            progress(len(chosen), len(chosen), "")

        return found

    def dump(
        self,
        folder: StrPath,
        *,
        converted: bool = False,
        progress: Progress | None = None,
        cancel: Cancel | None = None,
        workers: int | None = None,
        quality: Quality = Quality.CONSOLE,
    ) -> DumpReport:
        return dump(
            self.model,
            folder,
            converted=converted,
            directory=self.external_files,
            progress=progress,
            cancel=cancel,
            workers=workers,
            quality=quality,
        )

    def export_sounds(
        self,
        sounds: Iterable[Sound[Any]],
        folder: StrPath,
        *,
        progress: Progress | None = None,
        cancel: Cancel | None = None,
        workers: int | None = None,
        quality: Quality = Quality.CONSOLE,
    ) -> DumpReport:
        return export_sounds(
            self.model,
            [sound.item for sound in sounds],
            folder,
            directory=self.external_files,
            progress=progress,
            cancel=cancel,
            workers=workers,
            quality=quality,
        )

    def _require_own(self, items: Sequence[Item[Any]]) -> None:
        for item in items:
            if item.archive.model is not self.model:
                raise ArgumentError(f"item {item!r} belongs to another archive")

    def _duration(self, sound: model_items.Sound, where: ExternalFiles) -> Duration | None:
        try:
            return duration(self.model, sound, directory=where)
        except PysarCoreError:
            return None


def _model_of(archive: Archive | SoundArchive | None) -> SoundArchive | None:
    return archive.model if isinstance(archive, Archive) else archive


def _kind_or_none(kind: type[model_items.Sound] | type[Sound[Any]] | None) -> type[model_items.Sound] | None:
    return None if kind is None else model_kind(kind)
