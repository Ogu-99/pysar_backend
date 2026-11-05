"""Describe field availability in Wii sound archives.

Feature ranges cover known beta layouts and retail revisions. RSAR record definitions use these ranges to select
stored fields. They do not select the output version for an editable archive.
"""

from pysar_core.formats import FileKind
from pysar_core.versions import Feature, Version, VersionRange

# Only beta archive versions 0.7 and 0.9 are represented by known samples.
BETAS = (Version(0, 7), Version(0, 9))
RELEASES = VersionRange(Version(1, 0), Version(1, 4))
VERSIONS = VersionRange(BETAS[0], RELEASES.newest)

# Retail INFO uses typed references. Beta INFO keeps the same sections but uses plain offsets.
SDK_LAYOUT = Feature("the DataRef-based INFO layout", since=RELEASES.oldest)

STRING_TRIES = Feature("string tries", since=Version(0, 9))
SOUND_3D_PARAMS = Feature("3D parameters", since=Version(0, 9))
EXTERNAL_FILES = Feature("external files", since=Version(0, 9))

# Beta archives read sequence track counts and stream channel counts from the referenced files.
REMOTE_FILTERS = Feature("remote filters", since=Version(1, 0))
TRACK_ALLOCATION = Feature("the tracks and channels of sounds", since=Version(1, 0))
STREAM_START_POSITIONS = Feature("stream start positions", since=Version(1, 0))
PLAYER_LIMITS = Feature("player limits", since=Version(1, 0))
EXTERNAL_GROUPS = Feature("groups in external files", since=Version(1, 0))
FILE_SIZES = Feature("the sizes of external files", since=Version(1, 0))

# Version 1.0 embeds sound details after the common record. Later versions store a reference to separate details.
SOUND_COMMON_INFO_TABLE = Feature("common infos of sounds", since=Version(1, 1))
USER_PARAMS = Feature("user parameters", since=Version(1, 1))
ACTOR_PLAYERS = Feature("actor players", since=Version(1, 1))

PAN_MODES = Feature("pan modes and curves", since=Version(1, 2))
RELEASE_PRIORITY_FIX = Feature("the release priority fix", since=Version(1, 3))
STREAM_CHANNEL_COUNTS = Feature("stream channel counts", since=Version(1, 4))

FILE_VERSIONS: dict[VersionRange, dict[FileKind, VersionRange | None]] = {
    # Beta layouts were checked against RevoSampleSound.brsar (0.7) and skeleton.brsar (0.9).
    VersionRange(BETAS[0], BETAS[-1]): {
        FileKind.BANK: VersionRange(Version(0, 1), Version(0, 2)),
        FileKind.WAVE_SOUND: VersionRange(Version(0, 1), Version(0, 2)),
        FileKind.SEQUENCE: VersionRange(Version(0, 1), Version(0, 1)),
        FileKind.STREAM: VersionRange(Version(0, 1), Version(0, 1)),
        FileKind.WAVE_ARCHIVE: None,
        FileKind.WAVE: None,
    },
    VersionRange(Version(1, 0), Version(1, 0)): {
        FileKind.BANK: VersionRange(Version(0, 1), Version(1, 0)),
        FileKind.WAVE_SOUND: VersionRange(Version(0, 1), Version(1, 0)),
        FileKind.SEQUENCE: VersionRange(Version(0, 1), Version(0, 1)),
        FileKind.WAVE_ARCHIVE: None,
        FileKind.WAVE: None,
    },
    VersionRange(Version(1, 1), Version(1, 3)): {
        FileKind.BANK: VersionRange(Version(1, 0), Version(1, 1)),
        FileKind.WAVE_SOUND: VersionRange(Version(1, 0), Version(1, 2)),
        FileKind.SEQUENCE: VersionRange(Version(1, 0), Version(1, 0)),
        FileKind.STREAM: VersionRange(Version(1, 0), Version(1, 0)),
        FileKind.WAVE_ARCHIVE: None,
        FileKind.WAVE: None,
    },
    VersionRange(Version(1, 4), Version(1, 4)): {
        FileKind.BANK: VersionRange(Version(1, 0), Version(1, 2)),
        FileKind.WAVE_SOUND: VersionRange(Version(1, 0), Version(1, 3)),
        FileKind.SEQUENCE: VersionRange(Version(1, 0), Version(1, 0)),
        FileKind.STREAM: VersionRange(Version(1, 0), Version(1, 0)),
        FileKind.WAVE_ARCHIVE: VersionRange(Version(1, 0), Version(1, 0)),
    },
}
