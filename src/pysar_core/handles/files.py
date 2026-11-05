"""Add playback and export operations to standalone sound-file models.

File extends LooseFile without copying its parsed contents. Streams and waves can play directly. Sequences need an
archive with their instruments. Use archive_of() to assemble related standalone files for playback.
"""

from collections.abc import Collection
from dataclasses import fields
from pathlib import Path

from pysar_core.codec.audio import Audio
from pysar_core.convert.encoding import SampleFormat
from pysar_core.errors import UnsupportedError
from pysar_core.exporting import files as exports
from pysar_core.filesystem import StrPath
from pysar_core.formats import FileKind
from pysar_core.model.loose_files import LooseFile
from pysar_core.playback import playing, tracks
from pysar_core.playback import previews as previews
from pysar_core.playback.speakers import PlayingSound
from pysar_core.playback.timing import duration
from pysar_core.quality import Quality
from pysar_core.rendering.audio import DEFAULT_MAX_SECONDS, DEFAULT_TAIL_SECONDS
from pysar_core.sounds import StreamTiming, sound_formats
from pysar_core.sounds.streams import StreamTrack
from pysar_core.sounds.timing import Duration


class File(LooseFile):
    @classmethod
    def of(cls, loose: LooseFile) -> "File":
        """Wrap a standalone model while sharing its parsed contents."""
        return cls(**{field.name: getattr(loose, field.name) for field in fields(loose)})

    def play(
        self,
        *,
        loops: int | None = 0,
        max_seconds: float | None = None,
        tail_seconds: float = DEFAULT_TAIL_SECONDS,
        tracks: Collection[int] | None = None,
    ) -> PlayingSound:
        return playing.play(self, loops=loops, max_seconds=max_seconds, tail_seconds=tail_seconds, tracks=tracks)

    def render(
        self,
        *,
        loops: int = 0,
        max_seconds: float = DEFAULT_MAX_SECONDS,
        tail_seconds: float = DEFAULT_TAIL_SECONDS,
        tracks: Collection[int] | None = None,
    ) -> Audio:
        """Decode standalone audio with its stored sample rate and loop."""
        return playing.render(self, loops=loops, max_seconds=max_seconds, tail_seconds=tail_seconds, tracks=tracks)

    def preview(self, *, tracks: Collection[int] | None = None) -> previews.Preview:
        return previews.preview(self, tracks=tracks)

    def duration(self) -> Duration:
        return duration(self)

    def export(
        self,
        to: StrPath,
        *,
        loops: int = 0,
        tracks: Collection[int] | None = None,
        quality: Quality = Quality.CONSOLE,
        sample_format: SampleFormat | int | None = None,
    ) -> list[Path]:
        return exports.export(self, to=to, loops=loops, tracks=tracks, quality=quality, sample_format=sample_format)

    def export_tracks(self, to: StrPath, *, extension: str = ".wav", loops: int = 0) -> list[Path]:
        return exports.export_tracks(self, to=to, extension=extension, loops=loops)

    def stream_tracks(self) -> list[StreamTrack]:
        return tracks.stream_tracks(self)

    def timing(self) -> StreamTiming:
        """Read stream or wave duration and loop points without decoding samples."""
        formats = sound_formats(self.family, self.platform)
        if self.kind is FileKind.STREAM:
            return formats.stream_timing(self.contents)

        if self.kind is FileKind.WAVE:
            return formats.wave_timing(self.contents)

        raise UnsupportedError(f"cannot read standalone audio timing from {self.magic!r} files")
