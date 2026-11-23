"""Describe version-dependent NintendoWare archive fields.

Feature ranges select fields used by the archive records. The family adapters choose file versions separately from
these layout rules. No parser is loaded by this module.
"""

from pysar_core.platform import Family
from pysar_core.versions import Feature, Version, VersionRange, by_platform, family_versions

PLATFORM_VERSIONS = by_platform(
    {
        Family.CTR: VersionRange(Version(2, 0), Version(2, 3, 2)),
        Family.CAFE: VersionRange(Version(0, 1), Version(0, 2, 2)),
    },
    switch=VersionRange(Version(0, 1), Version(0, 2, 4)),
)
VERSIONS = family_versions(PLATFORM_VERSIONS)
CTR, CAFE = Family.CTR, Family.CAFE

WAVE_SOUND_SENDS = Feature("sends of wave sounds", since={CTR: Version(2, 0)}, dropped_in={CTR: Version(2, 2)})

STREAM_SOUND_FRONT_BYPASS = Feature(
    "front bypass for stream sounds", since={CTR: Version(2, 0)}, dropped_in={CTR: Version(2, 2)}
)

STREAM_SOUND_TRACKS = Feature("the tracks of stream sounds", since={CTR: Version(2, 3), CAFE: Version(0, 1)})
FULL_STREAM_SOUND_INFO = Feature(
    "the pitch, sends, extension and prefetch file of stream sounds", since={CTR: Version(2, 3, 1), CAFE: Version(0, 1)}
)
STREAM_SOUND_SENDS = Feature(
    "the pitch, sends and filters of stream sounds", since={CTR: Version(2, 3, 1), CAFE: Version(0, 2, 1)}
)

THIRD_AUX_BUS = Feature("a send to effect bus C", since={CAFE: Version(0, 1)})
STREAM_SOUND_OPTIONS = Feature(
    "optional values of stream sounds", since={CTR: Version(2, 0)}, dropped_in={CTR: Version(2, 3, 1)}
)

PREFETCH_STREAMS = Feature("prefetch streams", since={CTR: Version(2, 3, 2), CAFE: Version(0, 2, 2)})
PREFETCH_FILE_IDS = Feature(
    "room for the files of prefetch streams", since={CTR: Version(2, 3, 1), CAFE: Version(0, 2, 2)}
)

STREAM_BUFFER_TIMES = Feature(
    "the size of the buffers of streams", since={CTR: Version(2, 3, 2), CAFE: Version(0, 2, 2)}
)
UNREAD_BUFFER_TIMES = Feature(
    "the size of the buffers of streams, which the game ignores", since={CTR: Version(2, 3, 1), CAFE: Version(0, 2, 1)}
)

STREAM_FILES_LAST = Feature(
    "stream files at the end of the file table", since={CTR: Version(2, 3, 2), CAFE: Version(0, 2, 2)}
)

EMBEDDED_FILE_LOCATIONS = Feature(
    "locations for every file that groups embed", since={CTR: Version(2, 3), CAFE: Version(0, 1)}
)

REMOTE_FILTER = Feature("a filter for the speaker of Wii Remotes", since={CAFE: Version(0, 1)})

FILE_GROUPS = Feature("the groups of files", since={CAFE: Version(0, 1)})
