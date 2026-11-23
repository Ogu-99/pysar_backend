"""Resolve stream audio and archive-level playback metadata.

stream_of() decodes audio. stream_tracks() and stream_timing() read metadata without decoding samples.
Newer 3DS archives can override a stream file's track settings.

Stream sounds of file type AAC play an ADTS file (codec.aac) and keep their loop in the archive. Without the archive's
tracks, their channels pair up into stereo tracks. A looping one ends at its loop end like the consoles' stream files
do. The game jumps back there, and what the file holds after it never plays.

Where positions start depends on the console (aac_encoder_delay()). On the Wii U the audio starts after NintendoWare's
encoder delay and loop positions count from there. On the 3DS they count every sample the decoder puts out. Pokemon
Rumble World's loops end less than a frame before the end of their files, and its loop starts land on round times
counted that way. Paper Mario: Color Splash's files go on long past their loop ends, and its seams line up only after
the delay.

No looping HE-AAC stream has been seen yet. Brain Age: Concentration Training plays HE-AAC streams without loops. Loops
are taken to count samples at the doubled rate the decoder plays, which is the rate of the encoder's input.

Stream sounds of file type Opus play a Nintendo Opus file (formats/nxopus.py) on the Switch. Like AAC ones, they keep
their loop in the archive. nn::atk plays the file up to the end the archive gives (StreamSound.end), whether it loops or
not, and counts positions after the file's pre-skip. No Switch archive with Opus streams has been checked against this.
"""

import mmap
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, TypeVar

from pysar_core.binary import Buffer
from pysar_core.codec import aac
from pysar_core.codec.audio import Audio
from pysar_core.errors import FormatError, PysarCoreError, RenderError, UnsupportedError
from pysar_core.filesystem import StrPath
from pysar_core.formats import FileKind, nxopus
from pysar_core.formats.detection import detect
from pysar_core.formats.support import format_of
from pysar_core.model.external_files import ExternalFiles, external_files
from pysar_core.model.families import played_value
from pysar_core.model.items import StreamFileType, StreamSound, describe
from pysar_core.platform import Platform
from pysar_core.sounds import SoundFormats, Stream, StreamTiming, StreamTrack, sound_formats
from pysar_core.sounds.streams import stereo_pairs

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

from .files import _contents, _external_path, file_data

AacRead = TypeVar("AacRead", Audio, aac.AacInfo)
Found = TypeVar("Found")


def stream_of(archive: "SoundArchive", sound: StreamSound, directory: ExternalFiles | StrPath | None) -> Stream:
    """Decode a stream and apply track settings stored by the archive.

    Args:
        directory: Explicit companion search root. None uses the archive's retained search folders.
    """
    if sound.file_type is StreamFileType.AAC:
        audio = _aac_file(archive, sound, directory, aac.decode)
        loop = _aac_loop(sound, audio.sample_count)
        if loop is not None:
            audio = Audio([channel[: loop[1]] for channel in audio.channels], audio.sample_rate)
        audio.loop = loop
        tracks = stereo_pairs(audio.channel_count) if sound.tracks is None else _archive_tracks(archive, sound)
        return Stream(audio, tracks)

    if sound.file_type is StreamFileType.OPUS:
        audio = _opus_audio(sound, _opus_file(archive, sound, directory))
        tracks = stereo_pairs(audio.channel_count) if sound.tracks is None else _archive_tracks(archive, sound)
        return Stream(audio, tracks)

    contents, formats = _stream_file(archive, sound, directory)
    stream = formats.stream_of(contents)
    if sound.tracks is None:
        return stream

    return Stream(stream.audio, _archive_tracks(archive, sound))


def stream_tracks(
    archive: "SoundArchive", sound: StreamSound, directory: ExternalFiles | StrPath | None
) -> list[StreamTrack]:
    """Read track metadata without decoding audio. Archive overrides take precedence over file tracks."""
    if sound.tracks is not None:
        return _archive_tracks(archive, sound)

    if sound.file_type is StreamFileType.AAC:
        return stereo_pairs(_aac_info(archive, sound, directory).channel_count)

    if sound.file_type is StreamFileType.OPUS:
        return stereo_pairs(_opus_counts(archive, sound, directory)[0])

    tracks = _read_on_disk(archive, sound, directory, _tracks_in)
    if tracks is not None:
        return tracks

    contents, formats = _stream_file(archive, sound, directory)
    return formats.stream_tracks(contents)


def _archive_tracks(archive: "SoundArchive", sound: StreamSound) -> list[StreamTrack]:

    return [
        StreamTrack(
            tuple(track.channels),
            volume=track.volume,
            pan=track.pan,
            lpf_freq=played_value(archive, track, "lpf_freq"),
            biquad_type=played_value(archive, track, "biquad_type"),
            biquad_value=played_value(archive, track, "biquad_value"),
            main_send=played_value(archive, track, "main_send"),
        )
        for track in sound.tracks or []
    ]


def stream_timing(
    archive: "SoundArchive", sound: StreamSound, directory: ExternalFiles | StrPath | None
) -> StreamTiming:
    """Read sample timing and loop metadata without decoding audio."""
    if sound.file_type is StreamFileType.AAC:
        found = _aac_info(archive, sound, directory)
        loop = _aac_loop(sound, found.sample_count)
        return StreamTiming(found.sample_rate, found.sample_count if loop is None else loop[1], loop)

    if sound.file_type is StreamFileType.OPUS:
        end = _opus_end(sound, _opus_counts(archive, sound, directory)[1])
        return StreamTiming(nxopus.RATE, end, sound.loop)

    timing = _read_on_disk(archive, sound, directory, _timing_in)
    if timing is not None:
        return timing

    contents, formats = _stream_file(archive, sound, directory)
    return formats.stream_timing(contents)


def _read_on_disk(
    archive: "SoundArchive",
    sound: StreamSound,
    directory: ExternalFiles | StrPath | None,
    read: Callable[[memoryview], Found | None],
) -> Found | None:
    """Call read with the bytes of the sound's file on disk, without loading the file.

    Args:
        read: Gets a view of the mapped file. What it returns must not keep
            the view or a part of it.

    Returns:
        None when the sound's data is held in memory or read failed. Reading
        the whole file then raises the error that says why.
    """
    file = sound.file
    if file is None or file.external_path is None or not file.is_empty:
        return None

    path = _external_path(archive, file.external_path, external_files(directory), sound)
    # Reading whole files for the metadata of every stream of a game takes
    # gigabytes of reads. A mapped file only loads the pages that are touched.
    try:
        with open(path, "rb") as opened, mmap.mmap(opened.fileno(), 0, access=mmap.ACCESS_READ) as mapped:
            with memoryview(mapped) as view:
                return read(view)
    except (PysarCoreError, ValueError, BufferError):
        # An empty file can't be mapped. A failed read can leave views of the
        # mapping in its traceback, and closing the mapping then fails too.
        return None


def _timing_in(data: memoryview) -> StreamTiming | None:
    detected = detect(data, header_only=True)
    if detected.kind is not FileKind.STREAM:
        return None

    return sound_formats(detected.family, detected.platform).stream_summary(data).timing


def _tracks_in(data: memoryview) -> list[StreamTrack] | None:
    detected = detect(data, header_only=True)
    if detected.kind is not FileKind.STREAM:
        return None

    # Reading a stream takes views of its samples and doesn't touch them.
    contents = format_of(detected.family, detected.platform, detected.kind).read(data)
    return sound_formats(detected.family, detected.platform).stream_tracks(contents)


def aac_encoder_delay(platform: Platform) -> int:
    """Samples of the AAC core that AAC stream sounds of the platform leave out before their positions start."""
    return 0 if platform is Platform.THREE_DS else aac.NINTENDOWARE_ENCODER_DELAY


def _aac_file(
    archive: "SoundArchive",
    sound: StreamSound,
    directory: ExternalFiles | StrPath | None,
    read: Callable[[bytes, int], AacRead],
) -> AacRead:
    data = file_data(archive, sound, directory)
    stored = sound.file.external_path if sound.file is not None else None
    try:
        return read(data, aac_encoder_delay(archive.platform))
    except aac.DamagedAacError as err:
        raise RenderError(f"the AAC file {stored!r} of {describe(sound)} is damaged from frame {err.frame}") from err
    except (FormatError, UnsupportedError) as err:
        raise RenderError(f"cannot decode the AAC file {stored!r} of {describe(sound)}") from err


def _aac_info(archive: "SoundArchive", sound: StreamSound, directory: ExternalFiles | StrPath | None) -> aac.AacInfo:
    delay = aac_encoder_delay(archive.platform)
    found = _read_on_disk(archive, sound, directory, lambda data: aac.info(data, delay))
    return found if found is not None else _aac_file(archive, sound, directory, aac.info)


def _aac_loop(sound: StreamSound, sample_count: int) -> tuple[int, int] | None:
    if sound.loop is not None and not 0 <= sound.loop[0] < sound.loop[1] <= sample_count:
        raise RenderError(f"loop {sound.loop!r} of {describe(sound)} is outside its {sample_count} AAC samples")

    return sound.loop


def _opus_file(archive: "SoundArchive", sound: StreamSound, directory: ExternalFiles | StrPath | None) -> nxopus.NxOpus:
    data = file_data(archive, sound, directory)
    try:
        return nxopus.read(data)
    except (FormatError, UnsupportedError) as err:
        stored = sound.file.external_path if sound.file is not None else None
        raise RenderError(f"cannot read the Opus file {stored!r} of {describe(sound)}") from err


def _opus_counts(
    archive: "SoundArchive", sound: StreamSound, directory: ExternalFiles | StrPath | None
) -> tuple[int, int]:
    """Return the channel count of the sound's Opus file and the samples it decodes to."""
    found = _read_on_disk(archive, sound, directory, _counts_in)
    return found if found is not None else _counts_in(_opus_file(archive, sound, directory))


def _counts_in(data: Buffer | nxopus.NxOpus) -> tuple[int, int]:
    stream = data if isinstance(data, nxopus.NxOpus) else nxopus.read(data)
    return stream.channels, nxopus.sample_count(stream)


def _opus_end(sound: StreamSound, sample_count: int) -> int:
    """Return where an Opus stream sound stops. Its loop has to lie before."""
    end = sample_count if sound.end is None else sound.end
    if not 0 < end <= sample_count:
        raise RenderError(f"{describe(sound)} ends at sample {end!r}, its Opus file holds {sample_count}")

    if sound.loop is not None and not 0 <= sound.loop[0] < sound.loop[1] <= end:
        raise RenderError(f"loop {sound.loop!r} of {describe(sound)} is outside its {end} Opus samples")

    return end


def _opus_audio(sound: StreamSound, stream: nxopus.NxOpus) -> Audio:
    end = _opus_end(sound, nxopus.sample_count(stream))
    try:
        audio = nxopus.decode(stream, sample_count=end)
    except FormatError as err:
        stored = sound.file.external_path if sound.file is not None else None
        raise RenderError(f"cannot decode the Opus file {stored!r} of {describe(sound)}") from err

    audio.loop = sound.loop
    return audio


def _stream_file(
    archive: "SoundArchive", sound: StreamSound, directory: ExternalFiles | StrPath | None
) -> tuple[Any, SoundFormats]:
    file = sound.file
    if file is None or file.external_path is None:
        return _contents(archive, file, {FileKind.STREAM}, sound)

    data = file_data(archive, sound, directory)
    try:
        detected = detect(data)
    except FormatError:
        detected = None

    if detected is None or detected.kind is not FileKind.STREAM:
        stored = file.external_path
        raise RenderError(f"cannot play {describe(sound)}: file {stored!r} is not a stream")

    stream = format_of(detected.family, detected.platform, detected.kind).read(data)
    return stream, sound_formats(detected.family, detected.platform)
