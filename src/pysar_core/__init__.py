"""Open and edit Nintendo sound resources.

open() returns an archive handle or a standalone file handle. Container files expose their members through Container.
Archive handles keep edits undoable and provide playback and export methods. The model package exposes the data.

Alto recordings from Switch and Switch 2 open as read-only audio collections. Alto BFSAR archives are unsupported.
"""

from pysar_core._version import __version__
from pysar_core.convert.encoding import SampleFormat, encode
from pysar_core.errors import (
    FormatError,
    NotFoundError,
    PysarCoreError,
    RenderError,
    UnsupportedError,
    WriteError,
    error_code,
)
from pysar_core.exporting.files import export, export_tracks
from pysar_core.formats import Detected, FileKind
from pysar_core.formats.detection import detect
from pysar_core.formats.support import PlatformSupport, Target, platforms
from pysar_core.game_audio.jaudio.info import GameSection, game_info, game_name
from pysar_core.handles import (
    Archive,
    ArchiveFile,
    Bank,
    Container,
    Diagnosis,
    File,
    FileArchive,
    Group,
    Part,
    Player,
    Program,
    SequenceSound,
    Sound,
    SoundSet,
    StreamSound,
    Wave,
    WaveArchive,
    WaveSound,
    archive_of,
    diagnose_file,
    file_archive,
    new_stream_file,
    new_wave_file,
    open,
    open_archive,
    open_container,
)
from pysar_core.handles.opening import open_audio_collection
from pysar_core.importing import import_file
from pysar_core.model import SoundArchive
from pysar_core.model.findings import Certainty, Finding, Severity
from pysar_core.model.loose_files import LooseFile
from pysar_core.platform import ByteOrder, Family, Platform
from pysar_core.playback.notes import render_note
from pysar_core.playback.options import Variation
from pysar_core.playback.playing import play, render
from pysar_core.playback.previews import Preview, PreviewCache, preview
from pysar_core.playback.speakers import PlayingSound
from pysar_core.playback.timing import duration
from pysar_core.playback.tracks import sequence_tracks, stream_tracks
from pysar_core.playback.variations import sequence_variations
from pysar_core.quality import Quality
from pysar_core.sounds.banks import ProgramKind
from pysar_core.sounds.timing import Duration
from pysar_core.versions import Version, VersionRange

__all__ = [
    "Archive",
    "ArchiveFile",
    "Bank",
    "ByteOrder",
    "Certainty",
    "Container",
    "Detected",
    "Diagnosis",
    "Duration",
    "Family",
    "File",
    "FileArchive",
    "FileKind",
    "Finding",
    "FormatError",
    "GameSection",
    "Group",
    "LooseFile",
    "NotFoundError",
    "Part",
    "Platform",
    "PlatformSupport",
    "Player",
    "PlayingSound",
    "Preview",
    "PreviewCache",
    "Program",
    "ProgramKind",
    "PysarCoreError",
    "Quality",
    "RenderError",
    "SampleFormat",
    "SequenceSound",
    "Severity",
    "Sound",
    "SoundArchive",
    "SoundSet",
    "StreamSound",
    "Target",
    "UnsupportedError",
    "Variation",
    "Version",
    "VersionRange",
    "Wave",
    "WaveArchive",
    "WaveSound",
    "WriteError",
    "__version__",
    "archive_of",
    "detect",
    "diagnose_file",
    "duration",
    "encode",
    "error_code",
    "export",
    "export_tracks",
    "file_archive",
    "game_info",
    "game_name",
    "import_file",
    "new_stream_file",
    "new_wave_file",
    "open",
    "open_archive",
    "open_audio_collection",
    "open_container",
    "platforms",
    "play",
    "preview",
    "render",
    "render_note",
    "sequence_tracks",
    "sequence_variations",
    "stream_tracks",
]
