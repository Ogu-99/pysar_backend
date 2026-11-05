"""Dump stored archive files and optional audio conversions into a directory.

dump() writes archive contents. export_sounds() writes a chosen set of WAV files. Both build a temporary sibling
directory before publishing the result. Cancellation and I/O errors remove that temporary directory. Unsupported or
missing items become failures in the returned report and manifest.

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
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import BinaryIO, Protocol

from pysar_core.convert.archive import bank_to_dls, sound_to_midi
from pysar_core.errors import NotFoundError, PysarCoreError
from pysar_core.exporting.audio import ExportOptions, write_sound_wav
from pysar_core.exporting.workers import WorkerPool
from pysar_core.filesystem import StrPath
from pysar_core.formats import Detected
from pysar_core.formats.detection import detect
from pysar_core.formats.wav import write_wav
from pysar_core.model import SoundArchive, wave_contents
from pysar_core.model.external_files import ExternalFiles, external_files, path_parts
from pysar_core.model.files import RawWaveData, SoundFile, WaveArchive
from pysar_core.model.group_files import attach_group_files
from pysar_core.model.items import SequenceSound, Sound, describe
from pysar_core.model.opening import open_archive
from pysar_core.model.stored_waves import wave_audio
from pysar_core.quality import Quality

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


class _Kind(enum.Enum):
    FILE = enum.auto()
    WAVE_ARCHIVE = enum.auto()
    SOUND = enum.auto()
    MIDI = enum.auto()
    DLS = enum.auto()
    WAVES = enum.auto()


CONVERSION_KINDS = frozenset({_Kind.SOUND, _Kind.MIDI, _Kind.DLS, _Kind.WAVES})


@dataclass(frozen=True, slots=True)
class _Step:
    item: str
    kind: _Kind
    index: int
    path: Path
    quality: Quality = Quality.CONSOLE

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


def _step_files(archive: SoundArchive, file_search: ExternalFiles, step: _Step) -> Iterator[tuple[Path, _Data]]:
    index, path = step.index, step.path
    match step.kind:
        case _Kind.FILE:
            yield _file(archive.files[index], file_search, path)
        case _Kind.WAVE_ARCHIVE:
            yield from _wave_archive(archive, archive.wave_archives[index], path)
        case _Kind.SOUND:
            options = ExportOptions(loops=EXTRA_LOOPS, directory=file_search, quality=step.quality)
            yield (path, partial(write_sound_wav, archive=archive, name=index, options=options))
        case _Kind.MIDI:
            yield path, sound_to_midi(archive, archive.sounds[index])
        case _Kind.DLS:
            yield path, bank_to_dls(archive, archive.banks[index])
        case _Kind.WAVES:
            yield from _decoded_waves(archive, archive.wave_archives[index], path)


def _file(file: SoundFile, file_search: ExternalFiles, path: Path) -> tuple[Path, bytes]:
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


def _wave_archive(archive: SoundArchive, wave_archive: WaveArchive, path: Path) -> Iterator[tuple[Path, bytes]]:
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


_Outcome = list[Path] | str


def _run(folder: Path, job: _Job, progress: Progress | None, cancel: Cancel | None) -> DumpReport:
    if job.workers is not None and job.workers < 1:
        raise ValueError(f"worker count must be at least 1, got {job.workers!r}")
    if folder.exists():
        raise FileExistsError(f"dump folder already exists: {str(folder)!r}")

    staging = folder.with_name(f".{folder.name}.{secrets.token_hex(4)}.partial")
    staging.mkdir(parents=True)
    try:
        outcomes = _Running(job, staging, progress, cancel).outcomes()
        report = _report(folder, job.steps, outcomes)
        _write_manifest(staging, report)
        os.replace(staging, folder)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    if progress is not None:
        progress(len(job.steps), len(job.steps), "")

    return report


class _Running:
    def __init__(self, job: _Job, staging: Path, progress: Progress | None, cancel: Cancel | None) -> None:
        self.job = job
        self.staging = staging
        self.progress = progress
        self.cancel = cancel
        self.done = 0

    def outcomes(self) -> list[_Outcome]:
        steps = self.job.steps
        rendering = [index for index, step in enumerate(steps) if step.renders]
        count = self._worker_count(len(rendering))
        archive_copy = self._archive_copy() if count > 1 else None
        if archive_copy is None:
            return [self._run_step(step) for step in steps]

        outcomes: dict[int, _Outcome] = {}
        setup = (str(archive_copy), self.job.archive.path, self.job.file_search, self.staging)
        with WorkerPool(count, _start_worker, setup, _work) as pool:
            for index, step in enumerate(steps):
                if not step.renders:
                    outcomes[index] = self._run_step(step)

            tasks = [steps[index] for index in rendering]
            for task, outcome in pool.run(tasks, self._check_cancel):
                index = rendering[task]
                self._count(steps[index])
                outcomes[index] = outcome

        archive_copy.unlink()
        return [outcomes[index] for index in range(len(steps))]

    def _run_step(self, step: _Step) -> _Outcome:
        self._check_cancel()
        self._count(step)
        return _outcome(self.job.archive, self.job.file_search, self.staging, step)

    def _count(self, step: _Step) -> None:
        if self.progress is not None:
            self.progress(self.done, len(self.job.steps), step.item)

        self.done += 1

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


def _outcome(archive: SoundArchive, file_search: ExternalFiles, staging: Path, step: _Step) -> _Outcome:
    written: list[Path] = []
    try:
        for path, data in _step_files(archive, file_search, step):
            _write(staging / path, data)
            written.append(path)
    except PysarCoreError as error:
        # A failed item must not leave earlier companion files in the published dump.
        for path in written:
            (staging / path).unlink()

        return str(error)

    return written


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


def _start_worker(archive_copy: str, path: Path | None, file_search: ExternalFiles, staging: Path) -> _Worker:
    with open(archive_copy, "rb") as file:
        data = mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ)

    archive = open_archive(memoryview(data))
    # Memory-backed opening cannot find sibling group files without the original archive path.
    archive.path = path
    attach_group_files(archive)
    return _Worker(archive, file_search, staging, data)


def _work(worker: _Worker, step: _Step) -> _Outcome:
    return _outcome(worker.archive, worker.file_search, worker.staging, step)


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


__all__ = ["Cancel", "Cancelled", "DumpReport", "Failure", "Progress", "dump", "export_sounds"]
