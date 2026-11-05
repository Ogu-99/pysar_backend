"""Open and edit sound archives through a shared model.

Start with open_archive() to load a file or SoundArchive() to create an archive. SoundArchive owns its items and
records edits in History. Format-specific storage belongs to the family adapters. validate() reports save constraints.
"""

from pysar_core.model.archive import SoundArchive
from pysar_core.model.families import attach_companions
from pysar_core.model.files import RawWaveData, SoundFile, StoredFile, WaveArchive
from pysar_core.model.history import History
from pysar_core.model.items import (
    Bank,
    Group,
    GroupItem,
    GroupLoad,
    Player,
    PlayerLimits,
    SequenceSound,
    Sound,
    Sound3D,
    SoundSet,
    StreamFileType,
    StreamSound,
    StreamSoundTrack,
    WaveSound,
)
from pysar_core.model.opening import archive_of, is_compressed_archive, open_archive, root_of
from pysar_core.model.validation import Problem, Severity, validate

__all__ = [
    "Bank",
    "Group",
    "GroupItem",
    "GroupLoad",
    "History",
    "Player",
    "PlayerLimits",
    "Problem",
    "RawWaveData",
    "SequenceSound",
    "Severity",
    "Sound",
    "Sound3D",
    "SoundArchive",
    "SoundFile",
    "SoundSet",
    "StoredFile",
    "StreamFileType",
    "StreamSound",
    "StreamSoundTrack",
    "WaveArchive",
    "WaveSound",
    "archive_of",
    "attach_companions",
    "is_compressed_archive",
    "open_archive",
    "root_of",
    "validate",
]
