"""Expose Alto recordings through read-only archive models.

load_audio_collection() reads BWAV files and modern BARS resources. Folders keep external recordings on disk.
Switch and Switch 2 share this format. The platform selects a playback target and does not identify the game.
"""

import os
from pathlib import Path

from pysar_core import containers
from pysar_core.errors import ArgumentError, FormatError
from pysar_core.filesystem import StrPath
from pysar_core.formats import Detected, FileKind, bars, bwav
from pysar_core.formats.support import Target
from pysar_core.model.alto import READ_ONLY
from pysar_core.model.archive import SoundArchive
from pysar_core.model.files import SoundFile
from pysar_core.model.items import Player, StreamSound
from pysar_core.platform import Family, Platform
from pysar_core.versions import Version


def load_audio_collection(source: StrPath, *, platform: Platform | None = None) -> SoundArchive:
    """Open a recording file or recursively collect a resource folder.

    BARS prefetch entries resolve their full BWAV beside the resource or in its Stream folder. Unresolved entries stay
    visible but cannot play. External files remain on disk until playback.

    Args:
        platform: Switch or Switch 2. None uses Switch because both consoles share the resource format.

    Raises:
        ArgumentError: If the target platform cannot play Alto resources.
        FormatError: If the source has no supported recordings or a full recording does not match its BARS entry.
    """
    target_platform = Platform.SWITCH if platform is None else platform
    if target_platform not in (Platform.SWITCH, Platform.SWITCH_2):
        raise ArgumentError(f"recordings require a Switch or Switch 2 target, got {target_platform.name!r}")

    path = Path(source)
    archive = SoundArchive(Target.newest(target_platform, Family.ALTO))
    archive.path = path
    player = Player("Recordings")
    archive.players.append(player)
    if path.is_dir():
        _add_folder_recordings(archive, path, player)
    elif path.suffix.lower() == ".bwav":
        recording = bwav.read(path.read_bytes())
        _add_recording(archive, path.stem, recording, path, player)
    else:
        _add_bars_recordings(archive, path, player)

    if not archive.sounds:
        raise FormatError(f"collection {str(path)!r} contains no supported BWAV recordings")
    archive.history.refusal = READ_ONLY
    archive.history.mark_saved()
    return archive


def _add_folder_recordings(archive: SoundArchive, folder: Path, player: Player) -> None:
    paths = sorted(path for path in folder.rglob("*") if path.is_file())
    for path in paths:
        lower = path.name.lower()
        if lower.endswith((".bars", ".bars.zs")):
            relative = path.relative_to(folder)
            if relative.suffix.lower() == ".zs":
                relative = relative.with_suffix("")
            _add_bars_recordings(archive, path, player, relative.with_suffix("").as_posix())
        elif lower.endswith(".bwav"):
            name = path.relative_to(folder).with_suffix("").as_posix()
            _add_external_recording(archive, name, path, player)


def _add_bars_recordings(archive: SoundArchive, path: Path, player: Player, prefix: str = "") -> None:
    container = containers.open_container(path)
    contents = container.contents
    if not isinstance(contents, bars.Bars) or contents.version != bars.SWITCH_VERSION:
        raise FormatError(f"resource {str(path)!r} is not an Alto BARS resource with BWAV recordings")
    for entry in contents.entries:
        if entry.file is None:
            continue
        if bytes(entry.file[:4]) != bwav.MAGIC:
            raise FormatError(f"entry {entry.name!r} in BARS resource {str(path)!r} is not a BWAV recording")
        recording = bwav.read(entry.file)
        name = f"{prefix}/{entry.name}" if prefix else entry.name
        full = _find_full_recording(path, entry.name) if _is_partial(recording) else None
        if full is not None:
            _add_external_recording(archive, name, full, player, expected=recording)
        else:
            _add_recording(archive, name, recording, None, player)


def _find_full_recording(bars_path: Path, name: str) -> Path | None:
    # Asset names must not escape the folders used for full-recording lookup.
    if not name or Path(name).name != name or name in (".", "..") or "\\" in name:
        raise FormatError(f"recording name {name!r} in BARS resource {str(bars_path)!r} must be a single asset name")
    path = bars_path.with_suffix("") if bars_path.suffix.lower() == ".zs" else bars_path
    stem = path.stem
    candidates = (
        bars_path.parent / "Stream" / f"{name}.bwav",
        bars_path.parent / f"{stem}_Stream" / f"{name}.bwav",
        bars_path.parent / f"{name}.bwav",
    )
    return next((path for path in candidates if path.is_file()), None)


def _is_partial(recording: bwav.Bwav | bwav.Metadata) -> bool:
    return recording.prefetch or any(
        channel.sample_count < channel.original_sample_count for channel in recording.channels
    )


def _add_external_recording(
    archive: SoundArchive, name: str, path: Path, player: Player, *, expected: bwav.Bwav | None = None
) -> None:
    with path.open("rb") as source:
        metadata = bwav.read_metadata(source)
    if expected is not None:
        _check_full_recording(path, metadata, expected)
    directory = archive.directory
    assert directory is not None
    stored = os.path.relpath(path, directory)
    size = path.stat().st_size
    file = SoundFile(external_path=stored, external_size=size, declared=_declared_recording(archive, size))
    _add_stream_sound(archive, name, file, len(metadata.channels), player)


def _check_full_recording(path: Path, metadata: bwav.Metadata, expected: bwav.Bwav) -> None:
    if len(metadata.channels) != len(expected.channels) or metadata.checksum != expected.checksum:
        raise FormatError(f"recording {str(path)!r} does not match the BARS recording")
    if _is_partial(metadata) or any(
        (channel.sample_rate, channel.original_sample_count) != (prefix.sample_rate, prefix.original_sample_count)
        for channel, prefix in zip(metadata.channels, expected.channels, strict=True)
    ):
        raise FormatError(f"recording {str(path)!r} is not the full BARS recording")


def _add_recording(archive: SoundArchive, name: str, recording: bwav.Bwav, path: Path | None, player: Player) -> None:
    if path is not None and not _is_partial(recording):
        _add_external_recording(archive, name, path, player)
        return
    data = recording.original
    assert data is not None
    file = SoundFile(data, declared=_declared_recording(archive, len(data)))
    _add_stream_sound(archive, name, file, len(recording.channels), player)


def _declared_recording(archive: SoundArchive, size: int) -> Detected:
    return Detected("BWAV", FileKind.STREAM, Family.ALTO, archive.platform, Version(1, 0).of(Family.ALTO), size)


def _add_stream_sound(archive: SoundArchive, name: str, file: SoundFile, channels: int, player: Player) -> None:
    archive.files.append(file)
    archive.sounds.append(
        StreamSound(
            name=name,
            file=file,
            player=player,
            channel_count=channels,
            track_flags=(1 << ((channels + 1) // 2)) - 1,
            user_params=[],
            sound_3d=None,
        )
    )
