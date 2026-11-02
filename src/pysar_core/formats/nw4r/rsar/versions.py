from pysar_core.formats import FileKind
from pysar_core.versions import Feature, Version, VersionRange

# Archives before version 1.0 come from betas of Nintendo's tools but only
# the betas 0.7 and 0.9 are known.
BETAS = (Version(0, 7), Version(0, 9))
RELEASES = VersionRange(Version(1, 0), Version(1, 4))
VERSIONS = VersionRange(BETAS[0], RELEASES.newest)

# The general widely-known layout was introduced with version 1.0
# The betas have the same sections but INFO contains plain offsets instead.
SDK_LAYOUT = Feature("the DataRef-based INFO layout", since=RELEASES.oldest)

# Version 0.9 added the infamous string tries, the 3D parameters of sounds
# and files outside the archive
STRING_TRIES = Feature("string tries", since=Version(0, 9))
SOUND_3D_PARAMS = Feature("3D parameters", since=Version(0, 9))
EXTERNAL_FILES = Feature("external files", since=Version(0, 9))

# Version 1.0 added the remote filter of sounds, the tracks and channels that
# sounds allocate, where streams start, the limits of the players, groups in
# external files and the sizes of external files.
#
# The betas take the tracks of a sequence sound from its sequence and the
# channels of a stream sound from its stream instead, see TRACKS_FROM_SEQUENCE
# and CHANNELS_FROM_STREAM.
REMOTE_FILTERS = Feature("remote filters", since=Version(1, 0))
TRACK_ALLOCATION = Feature("the tracks and channels of sounds", since=Version(1, 0))
STREAM_START_POSITIONS = Feature("stream start positions", since=Version(1, 0))
PLAYER_LIMITS = Feature("player limits", since=Version(1, 0))
EXTERNAL_GROUPS = Feature("groups in external files", since=Version(1, 0))
FILE_SIZES = Feature("the sizes of external files", since=Version(1, 0))

# Since version 1.1, the sound table points at a common info of each sound,
# which points at the details of its kind of sound.
#
# Version 1.0 stores the details right after a shorter common info instead.
SOUND_COMMON_INFO_TABLE = Feature("common infos of sounds", since=Version(1, 1))
USER_PARAMS = Feature("user parameters", since=Version(1, 1))
ACTOR_PLAYERS = Feature("actor players", since=Version(1, 1))

# Sounds have pan modes and curves since version 1.2, and sequence and wave
# sounds the release priority fix since 1.3.
# Stream sounds store how many channels they load since 1.4.
PAN_MODES = Feature("pan modes and curves", since=Version(1, 2))
RELEASE_PRIORITY_FIX = Feature("the release priority fix", since=Version(1, 3))
STREAM_CHANNEL_COUNTS = Feature("stream channel counts", since=Version(1, 4))

FILE_VERSIONS: dict[VersionRange, dict[FileKind, VersionRange | None]] = {
    # Based of RevoSampleSound.brsar (v0.7) and skeleton.brsar (v0.9)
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
