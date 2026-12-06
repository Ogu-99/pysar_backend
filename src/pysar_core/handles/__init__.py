"""Expose archive handles and file-opening entry points.

open() returns application objects with editing and playback methods. Archive item collections provide typed handles.
The underlying editable data remains available through each archive's model and each item's item property.
"""

from pysar_core.formats.nw.grp import LoadFlag
from pysar_core.handles.archive import Archive
from pysar_core.handles.assembling import archive_of
from pysar_core.handles.banks import Bank, Program, Programs
from pysar_core.handles.collections import Banks, Files, Groups, Items, Players, Sounds, SoundSets, WaveArchives
from pysar_core.handles.containers import Container, open_container
from pysar_core.handles.file_archives import FileArchive, file_archive, new_stream_file, new_wave_file
from pysar_core.handles.files import File
from pysar_core.handles.groups import Group, SoundSet
from pysar_core.handles.items import ArchiveFile, Item, Player
from pysar_core.handles.opening import Diagnosis, diagnose_file, open, open_archive, open_audio_collection
from pysar_core.handles.sounds import SequenceSound, Sound, StreamSound, WaveSound
from pysar_core.handles.waves import Wave, WaveArchive, Waves
from pysar_core.handles.wrapping import Handle, Part, Setting
from pysar_core.pasting import Fidelity, Pasted
from pysar_core.sounds.banks import Zone

__all__ = [
    "Archive",
    "ArchiveFile",
    "Bank",
    "Banks",
    "Container",
    "Diagnosis",
    "Fidelity",
    "File",
    "FileArchive",
    "Files",
    "Group",
    "Groups",
    "Handle",
    "Item",
    "Items",
    "LoadFlag",
    "Part",
    "Pasted",
    "Player",
    "Players",
    "Program",
    "Programs",
    "SequenceSound",
    "Setting",
    "Sound",
    "SoundSet",
    "SoundSets",
    "Sounds",
    "StreamSound",
    "Wave",
    "WaveArchive",
    "WaveArchives",
    "WaveSound",
    "Waves",
    "Zone",
    "archive_of",
    "diagnose_file",
    "file_archive",
    "new_stream_file",
    "new_wave_file",
    "open",
    "open_archive",
    "open_audio_collection",
    "open_container",
]
