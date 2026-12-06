"""Make a sound play nothing while it keeps its name, ID and settings.

silence() is the entry point. Streams and wave sounds get a short silent recording with the original's channels and
sample rate. Waves keep their sample format. Streams use the family's default one. Sequences get code that ends at
once under the same start label. Each family's own replace path does the work, so a shared file is copied rather than
silencing the sounds that share it.

A silent SEQ sequence still opens the tracks the original opens and reads the
variables it reads, since the game can use them.
"""

import posixpath
from array import array
from dataclasses import replace

from pysar_core.codec.audio import Audio
from pysar_core.convert.encoding import SampleFormat
from pysar_core.errors import EditError, PysarCoreError, UnsupportedError
from pysar_core.model import sources, wave_contents
from pysar_core.model.archive import SoundArchive
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.edit_checks import check_references_to
from pysar_core.model.external_files import writable_parts
from pysar_core.model.families import is_se_engine, language_of_archive
from pysar_core.model.files import SoundFile
from pysar_core.model.items import SequenceSound, Sound, StreamFileType, StreamSound, WaveSound, describe
from pysar_core.model.sequence_files import JAISEQ_START, mml_sequence, replace_sequence, sequence_start
from pysar_core.model.stored_waves import wave_audio, wave_header
from pysar_core.model.stream_edits import replace_stream_audio, stream_file_data
from pysar_core.model.stream_info import update_stream_info
from pysar_core.model.wave_sound_edits import replace_wave_sound_audio
from pysar_core.platform import Family
from pysar_core.sequence.game_interface import GameInterface

SILENT_SECONDS = 0.1
# For a stream file that can't be read, like one missing next to the archive
UNREAD_SAMPLE_RATE = 32000
UNREAD_CHANNELS = 2


def silence(archive: SoundArchive, sound: Sound) -> None:
    """Replace what a sound plays with silence as one undoable edit.

    Raises:
        UnsupportedError: For a kind of sound with nothing to silence, or JAudio1's sound-effect engine.
    """
    check_references_to(archive, sound)
    with archive.history.edit(f"Silence {describe(sound)}"):
        if isinstance(sound, StreamSound):
            _silence_stream(archive, sound)
        elif isinstance(sound, WaveSound):
            _silence_wave(archive, sound)
        elif isinstance(sound, SequenceSound):
            _silence_sequence(archive, sound)
        else:
            raise UnsupportedError(f"cannot silence {describe(sound)}, which plays no audio of its own")


def _silence_stream(archive: SoundArchive, sound: StreamSound) -> None:
    file = sound.file
    if file is None:
        raise EditError(f"cannot silence {describe(sound)} without a stream file")

    if sound.file_type is StreamFileType.AAC:
        raise EditError(f"cannot silence {describe(sound)} with file type {sound.file_type.name!r}")

    audio = _silent(*_stream_shape(archive, sound))
    sharing = [user for user in archive.users(file) if user is not sound]
    if sharing and sound.file_type is StreamFileType.OPUS:
        # A stream file of its own, like an Opus sound gets for any sample format
        replace_stream_audio(archive, sound, audio, loop=False, sample_format=SampleFormat.DSP_ADPCM)
    elif sharing:
        _own_stream(archive, sound, file, audio)
    else:
        replace_stream_audio(archive, sound, audio, loop=False)

    # A prefetch file holds the start of the old audio, which would still play
    if sound.prefetch is not None:
        archive.set(sound, prefetch=None)


def _stream_shape(archive: SoundArchive, sound: StreamSound) -> tuple[int, int]:
    """Get the channel count and sample rate the silent stream keeps."""
    try:
        tracks = sources.stream_tracks(archive, sound, None)
        timing = sources.stream_timing(archive, sound, None)
    except (PysarCoreError, OSError):
        return sound.channel_count or UNREAD_CHANNELS, UNREAD_SAMPLE_RATE

    channels = 1 + max((channel for track in tracks for channel in track.channels), default=0)
    return channels, timing.sample_rate


def _own_stream(archive: SoundArchive, sound: StreamSound, shared: SoundFile, audio: Audio) -> None:
    """Give the sound a silent stream file of its own. The others keep playing the shared one."""
    data = stream_file_data(archive, audio, None)
    if shared.external_path is None or archive.family is Family.NITRO:
        file = SoundFile(data)
    else:
        file = SoundFile(data, external_path=_free_path(archive, shared.external_path, sound))

    archive.add(file)
    for group in archive.groups_of(shared):
        archive.add_to_group(group, file)

    archive.set(sound, file=file)
    update_stream_info(archive, sound, data)


def _free_path(archive: SoundArchive, beside: str, sound: StreamSound) -> str:
    """Name a new stream file after the sound, in the folder of the one it replaces."""
    folder = posixpath.dirname(beside)
    extension = posixpath.splitext(beside)[1]
    stem = sound.name or "SILENCE"
    taken = {file.external_path for file in archive.files}
    path = posixpath.join(folder, f"{stem}{extension}")
    number = 1
    while path in taken or archive.external_files.find(path) is not None:
        path = posixpath.join(folder, f"{stem}_{number}{extension}")
        number += 1

    writable_parts(path)
    return path


def _silence_wave(archive: SoundArchive, sound: WaveSound) -> None:
    wave_archive, index = sources.wave_of(archive, sound)
    original = wave_audio(archive, wave_archive, index)
    sample_format = None
    if not capabilities_of(archive).wave_systems:
        data = wave_contents.wave(archive, wave_archive, index)
        whole = archive.family is not Family.NITRO
        sample_format = wave_header(archive.family, archive.platform, data, whole=whole).sample_format

    audio = _silent(len(original.channels), original.sample_rate)
    replace_wave_sound_audio(archive, sound, audio, loop=False, sample_format=sample_format)


def _silence_sequence(archive: SoundArchive, sound: SequenceSound) -> None:
    if is_se_engine(archive, sound):
        raise UnsupportedError(f"cannot silence {describe(sound)}, the engine that plays the game's sound effects")

    jaiseq = archive.family in (Family.JAUDIO1, Family.JAUDIO2)
    label = sequence_start(sound, archive) or (JAISEQ_START if jaiseq else "main")
    text = f"{label}:\n    fin\n" if jaiseq else _silent_seq(archive, sound, label)
    replace_sequence(archive, sound, mml_sequence(archive, text), label)


def _silent_seq(archive: SoundArchive, sound: SequenceSound, label: str) -> str:
    """Write SEQ code that ends at once but still opens the tracks and reads the variables the original does.

    The game can use those tracks and variables. Variables the original writes
    aren't faked, since a made-up value could mislead the game.
    """
    game = _game_interface(archive, sound)
    tracks = sorted(game.tracks - {0}) if game is not None else []
    reads = sorted(game.reads) if game is not None else []
    lines = [f"{label}:"]
    if tracks:
        mask = sum(1 << track for track in {0, *tracks})
        lines.append(f"    alloc_track {mask:016b}")
        lines += [f"    open_track {track}, {label}_track_{track}" for track in tracks]

    lines += [f"    cmp_eq {variable}, 0" for variable in reads]
    lines.append("    fin")
    for track in tracks:
        lines += [f"{label}_track_{track}:", "    fin"]

    return "\n".join(lines) + "\n"


def _game_interface(archive: SoundArchive, sound: SequenceSound) -> GameInterface | None:
    """Return what the sound's code shares with the game, limited to its reserved tracks.

    None when the code can't be read.
    """
    try:
        sequence, start, places = sources.placed_code_of(archive, sound)
        game = language_of_archive(archive).game_interface(sequence, start, places)
    except PysarCoreError:
        return None

    return replace(game, tracks=game.reserved(sound.track_flags))


def _silent(channels: int, sample_rate: int) -> Audio:
    frames = max(1, round(sample_rate * SILENT_SECONDS))
    return Audio([array("h", bytes(2 * frames)) for _ in range(channels)], sample_rate, None)
