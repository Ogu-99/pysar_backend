"""Expose bank programs and instrument editing through handles.

Bank provides instrument import and note playback. Its programs collection addresses instruments by program number.
Use prepare_soundfont() for expensive conversion before applying the result while archive edits are synchronized.
"""

from collections.abc import Collection, Iterable, Iterator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from pysar_core import importing
from pysar_core.codec.audio import Audio
from pysar_core.convert.archive import PreparedSoundFont, prepare_soundfont
from pysar_core.convert.encoding import Loop, SampleFormat, sample_format_code
from pysar_core.errors import NotFoundError
from pysar_core.exporting import files as exports
from pysar_core.filesystem import FileSource, StrPath, read_file
from pysar_core.handles.items import ArchiveFile, Item
from pysar_core.handles.waves import Wave, WaveArchive, WaveSource, wave_file
from pysar_core.handles.wrapping import Setting, handles, register, unwrap
from pysar_core.model import bank_edits, jaudio_waves, sources
from pysar_core.model import items as model_items
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.edit_checks import contains
from pysar_core.model.new_files import new_wave_archive
from pysar_core.playback import notes
from pysar_core.playback.speakers import PlayingSound, play
from pysar_core.quality import Quality
from pysar_core.rendering import Playback
from pysar_core.rendering.audio import DEFAULT_TAIL_SECONDS
from pysar_core.sequence.tracks import MAX_VELOCITY
from pysar_core.sounds.banks import DEFAULT_ORIGINAL_KEY, Instrument, ProgramKind, Zone, zones_of
from pysar_core.sounds.banks import Program as ProgramData
from pysar_core.sounds.programs import program_of, single_zone
from pysar_core.sounds.waves import WaveSummary

if TYPE_CHECKING:
    from pysar_core.handles.archive import Archive
    from pysar_core.handles.sounds import SequenceSound


PROGRAMS = bank_edits.PROGRAMS


class Bank(Item[model_items.Bank]):
    __slots__ = ()
    name = Setting[str | None]()
    file = Setting[ArchiveFile | None]()
    wave_archives = Setting[Sequence[WaveArchive]]()

    wave_archive_slots = Setting[Sequence[int]]()

    wave_system = Setting[ArchiveFile | None]()

    @property
    def programs(self) -> "Programs":
        return Programs(self.archive, self.item)

    @property
    def sounds(self) -> "tuple[SequenceSound, ...]":
        playing = [
            sound
            for sound in self.archive.model.sounds
            if isinstance(sound, model_items.SequenceSound) and contains(sound.banks, self.item)
        ]
        return handles(self.archive, playing)

    @property
    def waves(self) -> list[WaveSummary]:
        waves = sources.instruments_of(self.archive.model, self.item).bank.waves
        return [waves.summary(index) for index in range(len(waves))]

    def play_note(self, program: int, key: int, *, velocity: int = MAX_VELOCITY) -> PlayingSound:
        """Hold a note until playback is stopped. The instrument then plays its release tail."""
        return play(self.prepare_note(program, key, velocity=velocity))

    def prepare_note(self, program: int, key: int, *, velocity: int = MAX_VELOCITY) -> Playback:
        """Prepare a held note for application playback without starting speaker output."""
        model = self.archive.model
        renderer = notes.note_renderer(model, self.item, program=program, key=key, velocity=velocity)
        return Playback(renderer)

    def render_note(
        self,
        program: int,
        key: int,
        *,
        velocity: int = MAX_VELOCITY,
        seconds: float,
        tail_seconds: float = DEFAULT_TAIL_SECONDS,
    ) -> Audio:
        """Render a note held for seconds followed by at most tail_seconds of release."""
        return notes.render_note(
            self.archive.model,
            self.item,
            program=program,
            key=key,
            velocity=velocity,
            seconds=seconds,
            tail_seconds=tail_seconds,
        )

    def export(self, to: StrPath, *, programs: Collection[int] | None = None) -> list[Path]:
        """Write the bank as DLS, SoundFont or its own file, by the extension.

        Args:
            programs: The program numbers to write, None for all. See exporting.files.export_programs().
        """
        directory = self.archive.external_files
        if programs is not None:
            return exports.export_programs(self.archive.model, self.item, programs, to=to, directory=directory)

        return exports.export(self.archive.model, self.item, to=to, directory=directory)

    def import_soundfont(
        self, soundfont: FileSource, *, sample_format: SampleFormat | int | None = None, closely: bool = False
    ) -> list[str]:
        """Replace instruments from DLS or SoundFont data as one edit.

        Returns:
            Warnings about source features the target format cannot preserve.
        """
        prepared = self.prepare_soundfont(soundfont, sample_format=sample_format, closely=closely)
        return prepared.apply()

    def prepare_soundfont(
        self, soundfont: FileSource, *, sample_format: SampleFormat | int | None = None, closely: bool = False
    ) -> PreparedSoundFont:
        """Convert instrument data without editing the archive.

        Apply the returned replacement while archive edits are synchronized. apply() rejects changes to the bank's file
        identity or archive target made during preparation.
        """
        read, _ = read_file(soundfont)
        return prepare_soundfont(
            self.archive.model,
            self.item,
            read,
            sample_format=sample_format_code(sample_format, self.archive.target),
            closely=closely,
        )

    def import_file(
        self,
        source: StrPath,
        *,
        loop: Loop = True,
        sample_format: SampleFormat | int | None = None,
        quality: Quality = Quality.CONSOLE,
    ) -> list[str]:
        return importing.import_file(
            self.archive.model, self.item, source, loop=loop, sample_format=sample_format, quality=quality
        )

    def instrument_wave(self, wave: Wave) -> int:
        """Resolve a wave handle to the index used by this bank's instruments."""
        model, wave_archive = self.archive.model, wave.wave_archive
        return bank_edits.instrument_wave(model, self.item, wave_archive, wave.index)


class Programs:
    """Address a bank's programs by number.

    Indexing accepts empty program slots. Iteration and len() include only programs with instruments.
    """

    def __init__(self, archive: "Archive", bank: model_items.Bank) -> None:
        self.archive = archive
        self.bank = bank

    def __getitem__(self, number: int) -> "Program":
        if number not in PROGRAMS:
            raise NotFoundError(f"program number must be 0-{PROGRAMS[-1]}, got {number!r}")

        return Program(self.archive, self.bank, number)

    def __iter__(self) -> Iterator["Program"]:
        for number, played in enumerate(self._played()):
            if played is not None:
                yield Program(self.archive, self.bank, number)

    def __len__(self) -> int:
        return sum(played is not None for played in self._played())

    def add(
        self,
        number: int,
        source: WaveSource,
        *,
        key: int = DEFAULT_ORIGINAL_KEY,
        wave_archive: WaveArchive | None = None,
        loop: Loop = True,
        sample_format: SampleFormat | int | None = None,
        quality: Quality = Quality.CONSOLE,
    ) -> "Program":
        """Assign a new wave instrument across the program's full key range.

        Args:
            key: MIDI key that plays the wave at its original pitch.
            wave_archive: Destination for the sample. None uses a suitable existing archive or creates one.
        """
        model, bank = self.archive.model, self.bank
        with model.history.edit(f"Add program {number} to {model_items.describe(bank)}"):
            target = unwrap(wave_archive) or bank_edits.wave_archive_for(model, bank)
            if target is None:
                target = new_wave_archive(model)

            if not capabilities_of(model).wave_systems:
                wave = wave_file(self.archive, target, source, loop, sample_format, quality)
                bank_edits.add_wave_program(model, bank, number, target, wave, key)
                return Program(self.archive, self.bank, number)

            # JAudio waves are records of a wave system, not files
            audio = source if isinstance(source, Audio) else importing.read_audio_file(source, quality=quality).audio
            encoded = jaudio_waves.encode_wave(
                model.family, audio, loop=loop, sample_format=sample_format, quality=quality, base_key=key
            )
            played = bank_edits.add_bank_wave(model, bank, target, encoded)
            bank_edits.set_program(model, bank, number, single_zone(Instrument(played, original_key=key)))

        return Program(self.archive, self.bank, number)

    def _played(self) -> list[ProgramData | None]:
        return sources.instruments_of(self.archive.model, self.bank).bank.programs

    def __repr__(self) -> str:
        return f"<Programs of {self.bank!r}, {len(self)}>"


class Program:
    def __init__(self, archive: "Archive", bank: model_items.Bank, number: int) -> None:
        self.archive = archive
        self.bank = bank
        self.number = number

    @property
    def zones(self) -> list[Zone]:
        return zones_of(self.program, self.number)

    @property
    def program(self) -> ProgramData | None:
        """Return the decoded instrument or None for an empty program slot."""
        programs = sources.instruments_of(self.archive.model, self.bank).bank.programs
        return programs[self.number] if self.number < len(programs) else None

    @property
    def kind(self) -> ProgramKind | None:
        """Return the stored instrument shape or None for an empty program slot."""
        bank = sources.instruments_of(self.archive.model, self.bank).bank
        return bank.kind(self.number)

    def set(self, zones: Iterable[Zone] | None) -> None:
        """Replace the instrument zones. None clears the program slot."""
        program = None if zones is None else program_of(zones)
        bank_edits.set_program(self.archive.model, self.bank, self.number, program)

    def move(self, to: int) -> "Program":
        """Move the instrument to another program number and clear its previous slot."""
        bank_edits.move_program(self.archive.model, self.bank, self.number, to)
        return Program(self.archive, self.bank, to)

    def remove(self) -> None:
        self.set(None)

    def play(self, key: int, *, velocity: int = MAX_VELOCITY) -> PlayingSound:
        bank = Bank(self.archive, self.bank)
        return bank.play_note(self.number, key, velocity=velocity)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Program):
            return False

        return other.bank is self.bank and other.number == self.number

    def __hash__(self) -> int:
        return hash((id(self.bank), self.number))

    def __repr__(self) -> str:
        return f"<Program {self.number} of {self.bank!r}>"


register(model_items.Bank, Bank)
