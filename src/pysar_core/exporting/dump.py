"""Dump stored archive files and optional audio conversions into a directory.

dump() writes archive contents. export_sounds() writes a chosen set of WAV files. Both build a temporary sibling
directory before publishing the result. Cancellation and I/O errors remove that temporary directory. Unsupported or
missing items become failures in the returned report and manifest.

export_files() writes sounds in the formats their targets name, into a new or an existing folder and without a
manifest. It suits apps that export while they play audio (isolate, worker_setup and lock). It can also report how
much of each target is rendered. Targets can render some tracks of a sound. A sound's track files line up.

Large jobs can render in worker processes. Workers reopen a saved snapshot with the archive's companion-file paths.
"""

import enum
import json
import mmap
import os
import re
import secrets
import shutil
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import BinaryIO, Protocol

from pysar_core.convert.archive import bank_to_dls, sound_to_midi
from pysar_core.errors import NotFoundError, PysarCoreError
from pysar_core.exporting.audio import ExportOptions, exported_audio, write_sound_wav
from pysar_core.exporting.files import exported_files
from pysar_core.exporting.workers import Report, WorkerPool
from pysar_core.filesystem import StrPath
from pysar_core.formats import Detected
from pysar_core.formats.detection import detect
from pysar_core.formats.wav import frame_count, pad_wav, write_wav
from pysar_core.model import SoundArchive, wave_contents
from pysar_core.model.external_files import ExternalFiles, external_files, path_parts
from pysar_core.model.files import RawWaveData, SoundFile, StoredFile, WaveArchive
from pysar_core.model.group_files import attach_group_files
from pysar_core.model.items import Bank, SequenceSound, Sound, describe
from pysar_core.model.opening import open_archive
from pysar_core.model.stored_waves import wave_audio
from pysar_core.quality import Quality
from pysar_core.sounds.alto import encode_opus

MANIFEST = "manifest.json"
EXTRA_LOOPS = 1
UNSAFE_FILENAME = re.compile(r"[^A-Za-z0-9_-]+")
ARCHIVE_COPY = ".archive"
# Small jobs finish sooner without process startup overhead.
PARALLEL_STEPS = 32
# Each worker holds an archive. Extra workers cost memory once disk access becomes the bottleneck.
MAX_WORKERS = 8


class Cancelled(PysarCoreError):
    """Signal cancellation after temporary output has been removed."""


class Cancel(Protocol):
    """Accept cancellation flags such as threading.Event."""

    def is_set(self) -> bool: ...


# Progress receives the completed count and total followed by the current item. The final item is empty.
Progress = Callable[[int, int, str], None]
# Receives a target's item and the share of it rendered so far, from 0 to below 1
RenderingProgress = Callable[[str, float], None]
# Runs first in each worker process. It must be importable for pickling.
WorkerSetup = Callable[[], None]


@dataclass(slots=True)
class Failure:
    """Record an item omitted from a dump and its error message."""

    item: str
    error: str


@dataclass(slots=True)
class DumpReport:
    """List paths relative to the output folder and items that could not be exported."""

    folder: Path
    written: list[Path] = field(default_factory=list)
    failures: list[Failure] = field(default_factory=list)


def dump(
    archive: SoundArchive,
    folder: StrPath,
    *,
    converted: bool = False,
    directory: ExternalFiles | StrPath | None = None,
    progress: Progress | None = None,
    cancel: Cancel | None = None,
    workers: int | None = None,
    quality: Quality = Quality.CONSOLE,
) -> DumpReport:
    """Create a directory containing archive files and a manifest.

    Args:
        converted: Also export sounds as WAV and sequences as MIDI. Banks become DLS files and waves become WAV files.
        directory: External-file lookup override. None uses the archive's search paths.
        workers: Process count for conversion. One stays in this process. None chooses up to MAX_WORKERS for large jobs.

    Raises:
        FileExistsError: If folder already exists.
        Cancelled: If the cancellation flag is set during export.
    """
    file_search = external_files(directory) or archive.external_files
    steps = list(_stored_steps(archive))
    if converted:
        steps += _converted_steps(archive, quality)

    job = _Job(archive, file_search, steps, workers)
    return _run(Path(folder), job, progress, cancel)


def export_sounds(
    archive: SoundArchive,
    sounds: Sequence[Sound],
    folder: StrPath,
    *,
    directory: ExternalFiles | StrPath | None = None,
    progress: Progress | None = None,
    cancel: Cancel | None = None,
    workers: int | None = None,
    quality: Quality = Quality.CONSOLE,
) -> DumpReport:
    """Create a directory of selected sounds as WAV files with a manifest.

    Worker selection and cancellation follow dump(). The destination must not exist.
    """
    file_search = external_files(directory) or archive.external_files
    numbers = {sound: number for number, sound in enumerate(archive.sounds)}
    steps = [_sound_step(numbers[sound], sound, Path(), quality) for sound in sounds]
    job = _Job(archive, file_search, steps, workers)
    return _run(Path(folder), job, progress, cancel)


@dataclass(frozen=True, slots=True)
class ExportTarget:
    """Name one file of export_files(): a sound or a bank and its path relative to the export folder.

    The extension picks the format like files.export(). Opus BWAV shares its extension with other BWAV files. Set opus
    for it.

    tracks picks the tracks to render, None for all. The WAV files of a sound's picked tracks come out equally long.
    Shorter ones end in silence. Stacked in a DAW they line up.

    A bank takes neither opus nor tracks. It exports as DLS, as a SoundFont
    or as its own file.
    """

    item: Sound | Bank
    path: Path
    opus: bool = False
    tracks: tuple[int, ...] | None = None


def export_files(
    archive: SoundArchive,
    targets: Sequence[ExportTarget],
    folder: StrPath,
    *,
    options: ExportOptions | None = None,
    directory: ExternalFiles | StrPath | None = None,
    progress: Progress | None = None,
    cancel: Cancel | None = None,
    workers: int | None = None,
    isolate: bool = False,
    worker_setup: WorkerSetup | None = None,
    lock: AbstractContextManager[object] | None = None,
    replace_existing: bool = False,
    rendering: RenderingProgress | None = None,
) -> DumpReport:
    """Write sounds and banks to files of the formats their targets name.

    A new folder appears complete or not at all, like with dump(). Into an existing folder the files move at the end.
    An existing file keeps its place unless replace_existing is set, and its target fails. Cancellation and I/O errors
    leave the folder as it was. Failures name the target path.

    Args:
        options: Loops, fade and quality of rendered audio. Its directory is ignored in favor of directory.
        workers: Process count like dump(). Each process renders whole targets.
        isolate: Render in worker processes even for one target. Keeps simulation out of a process that plays audio.
            Archives without a snapshot (unsaved external edits, collections that can't save) still render here.
        worker_setup: Runs first in each worker process, like lowering its priority.
        lock: Held while this process reads the archive, for the snapshot and for each target rendered here.
        rendering: Hears about targets while they render, about ten times a second each at most. Targets of unknown
            length report nothing. Calls come on the calling thread. A target rendered here calls with the lock held.

    Raises:
        Cancelled: If the cancellation flag is set during export.
        NotFoundError: If a target's sound or bank is no longer in the archive.
    """
    file_search = external_files(directory) or archive.external_files
    options = replace(options or ExportOptions(), directory=None)
    # The numbers of the sounds and banks are filled in under the lock with the snapshot (_Running.numbered()).
    steps = [
        _Step(
            target.path.as_posix(),
            _Kind.EXPORT_BANK if isinstance(target.item, Bank) else _Kind.EXPORT,
            -1,
            target.path,
            options.quality,
            _picked(options, target),
            target.opus,
        )
        for target in targets
    ]
    items = [target.item for target in targets]
    job = _Job(archive, file_search, steps, workers, isolate, worker_setup, lock or nullcontext(), items, rendering)
    destination = Path(folder)
    if not destination.is_dir():
        return _run(destination, job, progress, cancel, manifest=False)

    return _run_into(destination, job, progress, cancel, replace_existing)


def _picked(options: ExportOptions, target: ExportTarget) -> ExportOptions:
    return options if target.tracks is None else replace(options, tracks=target.tracks)


class _Kind(enum.Enum):
    FILE = enum.auto()
    WAVE_ARCHIVE = enum.auto()
    SOUND = enum.auto()
    MIDI = enum.auto()
    DLS = enum.auto()
    WAVES = enum.auto()
    EXPORT = enum.auto()
    EXPORT_BANK = enum.auto()


CONVERSION_KINDS = frozenset({_Kind.SOUND, _Kind.MIDI, _Kind.DLS, _Kind.WAVES, _Kind.EXPORT, _Kind.EXPORT_BANK})


@dataclass(frozen=True, slots=True)
class _Step:
    item: str
    kind: _Kind
    index: int
    path: Path
    quality: Quality = Quality.CONSOLE
    # Only for EXPORT and EXPORT_BANK steps
    options: ExportOptions | None = None
    opus: bool = False

    @property
    def renders(self) -> bool:
        return self.kind in CONVERSION_KINDS


def _stored_steps(archive: SoundArchive) -> Iterator[_Step]:
    for number, file in enumerate(archive.files):
        label = _label(number, _first_user(archive, file))
        yield _Step(label, _Kind.FILE, number, Path("files") / label)

    for number, wave_archive in enumerate(archive.wave_archives):
        label = _label(number, _first_user(archive, wave_archive))
        path = Path("wave_archives") / label
        yield _Step(label, _Kind.WAVE_ARCHIVE, number, path)


def _converted_steps(archive: SoundArchive, quality: Quality) -> Iterator[_Step]:
    for number, sound in enumerate(archive.sounds):
        yield _sound_step(number, sound, Path("sounds"), quality)

    for number, sound in enumerate(archive.sounds):
        if isinstance(sound, SequenceSound):
            path = Path("midi") / f"{_label(number, sound)}.mid"
            yield _Step(describe(sound), _Kind.MIDI, number, path)

    for number, bank in enumerate(archive.banks):
        path = Path("dls") / f"{_label(number, bank)}.dls"
        yield _Step(describe(bank), _Kind.DLS, number, path)

    for number, wave_archive in enumerate(archive.wave_archives):
        label = _label(number, _first_user(archive, wave_archive))
        yield _Step(label, _Kind.WAVES, number, Path("waves") / label)


def _sound_step(number: int, sound: Sound, folder: Path, quality: Quality) -> _Step:
    path = folder / f"{_label(number, sound)}.wav"
    return _Step(describe(sound), _Kind.SOUND, number, path, quality)


# A writer streams long sounds without keeping their complete output in memory.
_Data = bytes | Callable[[BinaryIO], None]


def _step_files(
    archive: SoundArchive, file_search: ExternalFiles, step: _Step, report: Report | None
) -> Iterator[tuple[Path, _Data]]:
    index, path = step.index, step.path
    match step.kind:
        case _Kind.FILE:
            yield _file(archive.files[index], file_search, path)
        case _Kind.WAVE_ARCHIVE:
            yield from _wave_archive(archive, archive.wave_archives[index], file_search, path)
        case _Kind.SOUND:
            options = ExportOptions(loops=EXTRA_LOOPS, directory=file_search, quality=step.quality)
            yield (path, partial(write_sound_wav, archive=archive, name=index, options=options))
        case _Kind.MIDI:
            yield path, sound_to_midi(archive, archive.sounds[index])
        case _Kind.DLS:
            yield path, bank_to_dls(archive, archive.banks[index])
        case _Kind.WAVES:
            yield from _decoded_waves(archive, archive.wave_archives[index], path)
        case _Kind.EXPORT:
            yield from _exported(archive, file_search, step, report)
        case _Kind.EXPORT_BANK:
            assert step.options is not None
            options = replace(step.options, directory=file_search)
            yield from exported_files(archive, archive.banks[index], path, options).items()


def _exported(
    archive: SoundArchive, file_search: ExternalFiles, step: _Step, report: Report | None
) -> Iterator[tuple[Path, _Data]]:
    assert step.options is not None
    options = replace(step.options, directory=file_search, progress=report)
    if step.opus:
        yield step.path, encode_opus(exported_audio(archive, step.index, options))
    elif step.path.suffix.lower() == ".wav":
        yield step.path, partial(write_sound_wav, archive=archive, name=step.index, options=options)
    else:
        yield from exported_files(archive, step.index, step.path, options).items()


def _file(file: StoredFile, file_search: ExternalFiles, path: Path) -> tuple[Path, bytes]:
    if not file.is_external:
        data = file.data
        return path.with_suffix(_extension(data)), data

    stored = file.external_path or ""
    # Archive paths can contain parent traversal. Exported paths must stay under the dump folder.
    parts = [part for part in path_parts(stored) if part != ".."]
    if not file.is_empty:
        return Path("external", *parts), file.data

    found = file_search.find(stored)
    if found is None:
        raise NotFoundError(f"external file {stored!r} was not found")

    return Path("external", *parts), found.read_bytes()


def _wave_archive(
    archive: SoundArchive, wave_archive: WaveArchive, file_search: ExternalFiles, path: Path
) -> Iterator[tuple[Path, bytes]]:
    if wave_archive.is_external:
        yield _file(wave_archive, file_search, path)
        return

    if not isinstance(wave_archive, RawWaveData):
        data = wave_archive.data
        yield path.with_suffix(_extension(data, wave_archive.declared)), data
        return

    # Raw sample storage needs a separate header for each exported wave.
    for index, wave in enumerate(wave_contents.waves(archive, wave_archive)):
        yield path / f"{index}{_extension(wave)}", wave


def _decoded_waves(archive: SoundArchive, wave_archive: WaveArchive, path: Path) -> Iterator[tuple[Path, bytes]]:
    for index in range(wave_contents.wave_count(archive, wave_archive)):
        audio = wave_audio(archive, wave_archive, index)
        yield path / f"{index}.wav", write_wav(audio)


@dataclass(slots=True)
class _Job:
    archive: SoundArchive
    file_search: ExternalFiles
    steps: list[_Step]
    workers: int | None
    isolate: bool = False
    worker_setup: WorkerSetup | None = None
    lock: AbstractContextManager[object] = field(default_factory=nullcontext)
    # The sounds of EXPORT steps and the banks of EXPORT_BANK steps, in step order
    items: Sequence[Sound | Bank] = ()
    rendering: RenderingProgress | None = None


_Outcome = list[Path] | str


def _run(
    folder: Path, job: _Job, progress: Progress | None, cancel: Cancel | None, *, manifest: bool = True
) -> DumpReport:
    _check_workers(job)
    if folder.exists():
        raise FileExistsError(f"dump folder already exists: {str(folder)!r}")

    staging = folder.with_name(f".{folder.name}.{secrets.token_hex(4)}.partial")
    staging.mkdir(parents=True)
    try:
        outcomes = _Running(job, staging, progress, cancel).outcomes()
        report = _report(folder, job.steps, outcomes)
        if manifest:
            _write_manifest(staging, report)
        os.replace(staging, folder)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    if progress is not None:
        progress(len(job.steps), len(job.steps), "")

    return report


def _run_into(
    folder: Path, job: _Job, progress: Progress | None, cancel: Cancel | None, replace_existing: bool
) -> DumpReport:
    _check_workers(job)
    staging = folder / f".export.{secrets.token_hex(4)}.partial"
    staging.mkdir()
    try:
        outcomes = _Running(job, staging, progress, cancel).outcomes()
        # Files appear in the folder only once all of them are rendered.
        outcomes = [
            outcome if isinstance(outcome, str) else _move_in(staging, folder, outcome, replace_existing)
            for outcome in outcomes
        ]
        report = _report(folder, job.steps, outcomes)
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    if progress is not None:
        progress(len(job.steps), len(job.steps), "")

    return report


def _move_in(staging: Path, folder: Path, written: list[Path], replace_existing: bool) -> _Outcome:
    if not replace_existing:
        taken = [path for path in written if (folder / path).exists()]
        if taken:
            return f"file already exists: {str(folder / taken[0])!r}"

    for path in written:
        target = folder / path
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staging / path, target)

    return written


def _check_workers(job: _Job) -> None:
    if job.workers is not None and job.workers < 1:
        raise ValueError(f"worker count must be at least 1, got {job.workers!r}")


class _Running:
    def __init__(self, job: _Job, staging: Path, progress: Progress | None, cancel: Cancel | None) -> None:
        self.job = job
        self.staging = staging
        self.progress = progress
        self.cancel = cancel
        self.done = 0

    def outcomes(self) -> list[_Outcome]:
        rendering = [index for index, step in enumerate(self.job.steps) if step.renders]
        count = self._worker_count(len(rendering))
        archive_copy = None
        with self.job.lock:
            steps = self._numbered()
            if count > 1 or (self.job.isolate and rendering):
                archive_copy = self._archive_copy()
        if archive_copy is None:
            done = [self._run_step(step) for step in steps]
            _line_up(self.staging, steps, done)
            return done

        outcomes: dict[int, _Outcome] = {}
        job = self.job
        reports = job.rendering is not None
        setup = (str(archive_copy), job.archive.path, job.file_search, self.staging, reports, job.worker_setup)
        with WorkerPool(count, _start_worker, setup, _work) as pool:
            for index, step in enumerate(steps):
                if not step.renders:
                    outcomes[index] = self._run_step(step)

            tasks = [steps[index] for index in rendering]

            def reported(task: int, share: float) -> None:
                if job.rendering is not None:
                    job.rendering(tasks[task].item, share)

            for task, outcome in pool.run(tasks, self._check_cancel, reported):
                outcomes[rendering[task]] = outcome
                # Told once done. The count includes it.
                self.done += 1
                self._tell(tasks[task])

        archive_copy.unlink()
        done = [outcomes[index] for index in range(len(steps))]
        _line_up(self.staging, steps, done)
        return done

    def _numbered(self) -> list[_Step]:
        job = self.job
        if not job.items:
            return job.steps

        # Sounds and banks count from 0 each. A step's kind tells which list its number is for.
        archive = job.archive
        numbers: dict[Sound | Bank, int] = {sound: number for number, sound in enumerate(archive.sounds)}
        numbers.update({bank: number for number, bank in enumerate(archive.banks)})
        gone = [item for item in job.items if item not in numbers]
        if gone:
            raise NotFoundError(f"{describe(gone[0])} is no longer in the archive")

        return [replace(step, index=numbers[item]) for step, item in zip(job.steps, job.items, strict=True)]

    def _run_step(self, step: _Step) -> _Outcome:
        self._check_cancel()
        self._tell(step)
        self.done += 1
        rendering = self.job.rendering
        report = None if rendering is None else partial(rendering, step.item)
        with self.job.lock:
            return _outcome(self.job.archive, self.job.file_search, self.staging, step, report)

    def _tell(self, step: _Step) -> None:
        if self.progress is not None:
            self.progress(self.done, len(self.job.steps), step.item)

    def _check_cancel(self) -> None:
        if self.cancel is not None and self.cancel.is_set():
            raise Cancelled("dump cancelled")

    def _worker_count(self, rendering: int) -> int:
        workers = self.job.workers
        if workers is None:
            enough = rendering >= PARALLEL_STEPS
            workers = min(os.cpu_count() or 1, MAX_WORKERS) if enough else 1

        return max(1, min(workers, rendering))

    def _archive_copy(self) -> Path | None:
        archive = self.job.archive
        stored = [*archive.files, *archive.wave_archives]
        # Saving the snapshot omits external file edits held only in memory.
        if any(file.is_external and not file.is_empty for file in stored):
            return None

        try:
            parts = archive.to_parts()
        except PysarCoreError:
            return None

        archive_copy = self.staging / ARCHIVE_COPY
        with open(archive_copy, "wb") as file:
            file.writelines(parts.parts)

        return archive_copy


def _outcome(
    archive: SoundArchive, file_search: ExternalFiles, staging: Path, step: _Step, report: Report | None = None
) -> _Outcome:
    written: list[Path] = []
    try:
        for path, data in _step_files(archive, file_search, step, report):
            _write(staging / path, data)
            written.append(path)
    except PysarCoreError as error:
        # A failed item must not leave earlier companion files in the published dump.
        for path in written:
            (staging / path).unlink()

        return str(error)

    return written


def _line_up(staging: Path, steps: list[_Step], outcomes: list[_Outcome]) -> None:
    """Pad the WAV files of each sound's picked tracks with silence to the longest of them.

    A track can end sooner on its own than among the others.
    """
    stems: dict[int, list[Path]] = {}
    for step, outcome in zip(steps, outcomes, strict=True):
        if step.options is None or step.options.tracks is None or isinstance(outcome, str):
            continue

        waves = [staging / path for path in outcome if path.suffix.lower() == ".wav"]
        stems.setdefault(step.index, []).extend(waves)

    for paths in stems.values():
        counts = [_frames(path) for path in paths]
        longest = max(counts, default=0)
        for path, count in zip(paths, counts, strict=True):
            if count < longest:
                with open(path, "r+b") as file:
                    pad_wav(file, longest)


def _frames(path: Path) -> int:
    with open(path, "rb") as file:
        return frame_count(file)


def _write(target: Path, data: _Data) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        target.write_bytes(data)
        return

    try:
        with open(target, "wb") as file:
            data(file)
    except BaseException:
        target.unlink()
        raise


def _report(folder: Path, steps: list[_Step], outcomes: list[_Outcome]) -> DumpReport:
    report = DumpReport(folder)
    for step, outcome in zip(steps, outcomes, strict=True):
        if isinstance(outcome, str):
            report.failures.append(Failure(step.item, outcome))
        else:
            report.written += outcome

    return report


def _write_manifest(staging: Path, report: DumpReport) -> None:
    manifest = {
        "written": [path.as_posix() for path in report.written],
        "failures": [{"item": failure.item, "error": failure.error} for failure in report.failures],
    }
    (staging / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n")


@dataclass(slots=True)
class _Worker:
    archive: SoundArchive
    file_search: ExternalFiles
    staging: Path
    # Keep the mapping alive while model files borrow its bytes.
    data: mmap.mmap
    # Whether the pool's caller hears rendering progress
    reports: bool


def _start_worker(
    archive_copy: str,
    path: Path | None,
    file_search: ExternalFiles,
    staging: Path,
    reports: bool,
    setup: WorkerSetup | None,
) -> _Worker:
    if setup is not None:
        setup()

    with open(archive_copy, "rb") as file:
        data = mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ)

    archive = open_archive(memoryview(data))
    # Memory-backed opening cannot find sibling group files without the original archive path.
    archive.path = path
    attach_group_files(archive)
    return _Worker(archive, file_search, staging, data, reports)


def _work(worker: _Worker, step: _Step, report: Report) -> _Outcome:
    return _outcome(worker.archive, worker.file_search, worker.staging, step, report if worker.reports else None)


def _first_user(archive: SoundArchive, item: SoundFile | WaveArchive) -> object:
    for user in archive.users(item):
        if isinstance(user, SoundFile | WaveArchive):
            user = _first_user(archive, user)

        if getattr(user, "name", None):
            return user

    return item


def _label(number: int, item: object) -> str:
    name = getattr(item, "name", None) or type(item).__name__
    return f"{number}_{UNSAFE_FILENAME.sub('_', name)}"


def _extension(data: bytes, declared: Detected | None = None) -> str:
    try:
        detected = declared if declared is not None else detect(data)
    except PysarCoreError:
        return ".bin"

    return detected.kind.extension(detected.family)


__all__ = [
    "Cancel",
    "Cancelled",
    "DumpReport",
    "ExportTarget",
    "Failure",
    "Progress",
    "RenderingProgress",
    "WorkerSetup",
    "dump",
    "export_files",
    "export_sounds",
]
