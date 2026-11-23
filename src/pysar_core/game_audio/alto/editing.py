"""Edit the recordings of an Alto collection through archive history.

Each edit is one undoable step that keeps the BWAV, every BARS entry using it and its AMTA records in step. Prefetch
copies are rebuilt from the full recording when saving (mods.py).

Replacing audio is split for callers that hold a lock: encode_recording() is pure and slow, replace_recording() is
fast and edits the archive. replace_audio() does both.

    >>> recording = encode_recording(recording_data(archive, sound), "new.wav")
    >>> replace_recording(archive, sound, recording)

A replacement keeps the old recording's channel layout. It keeps its codec unless another one is chosen. The new
audio's sample rate is kept, except Opus always plays at 48 kHz. AMTA records get the new loop flag, sample peak and
loudness (codec.loudness). Their amplitude envelope and one unidentified level stay as they were.
"""

from array import array
from collections.abc import Sequence
from dataclasses import dataclass

from pysar_core.codec import dsp_adpcm, pcm
from pysar_core.codec.audio import Audio, SampleArray
from pysar_core.codec.loudness import Loudness, measure
from pysar_core.codec.resampling import resampled
from pysar_core.convert.encoding import AudioSource, Loop, SampleFormat, audio_of
from pysar_core.errors import EditError, UnsupportedError
from pysar_core.formats import amta, bars, bwav, nxopus
from pysar_core.game_audio.alto import voice_tables
from pysar_core.game_audio.alto.collections import declared_recording, is_partial, without_suffixes
from pysar_core.game_audio.alto.resources import Collection, Entry, Resource, layout_of
from pysar_core.model.archive import SoundArchive
from pysar_core.model.files import SoundFile
from pysar_core.model.items import StreamSound, describe
from pysar_core.model.sources.files import stored_file_data
from pysar_core.platform import ByteOrder
from pysar_core.quality import Quality
from pysar_core.sounds import alto as alto_sounds

CODECS = {SampleFormat.PCM16: bwav.FORMAT_PCM16, SampleFormat.DSP_ADPCM: bwav.FORMAT_ADPCM}
CODEC_NAMES = {bwav.FORMAT_PCM16: "PCM16", bwav.FORMAT_ADPCM: "DSP-ADPCM", bwav.FORMAT_OPUS: "Opus"}
# Retail Opus channels average about 80 kbit/s.
OPUS_BITRATE = 80000
# BWAV pan codes. Other codes take a mix of both sides.
LEFT_PANS = (0, 4)
RIGHT_PANS = (1, 5)
FULL_SCALE = 32768


@dataclass(frozen=True, slots=True)
class Recording:
    """An encoded BWAV ready to replace a recording or join a BARS.

    Attributes:
        peak: Highest absolute sample as a fraction of full scale.
        loudness: As codec.loudness measures it.
    """

    data: bytes
    loops: bool
    peak: float
    codec: int
    channel_count: int
    loudness: Loudness


def collection_of(archive: SoundArchive) -> Collection:
    collection = layout_of(archive)
    if collection is None:
        raise EditError("archive isn't an Alto collection opened from disk")
    return collection


def recording_data(archive: SoundArchive, sound: StreamSound) -> bytes:
    """Read a sound's full recording, from memory or its stream file. Call with the archive's lock held."""
    file = _file_of(sound)
    data = stored_file_data(archive, file, None, sound)
    if is_partial(bwav.read(data)):
        raise UnsupportedError(f"{describe(sound)} holds only a prefetch copy and its full recording is missing")
    return data


def codecs_of(archive: SoundArchive, sound: StreamSound | None = None) -> list[int]:
    """List the codecs a replacement may use, DSP-ADPCM and PCM16 first. Opus only where the game uses it.

    A voice line the game's voice table describes stays DSP-ADPCM, since the table only holds DSP-ADPCM values.
    """
    collection = collection_of(archive)
    if sound is not None and sound.file is not None and voice_tables.table_of(collection, sound.file) is not None:
        return [bwav.FORMAT_ADPCM]
    found = [bwav.FORMAT_ADPCM, bwav.FORMAT_PCM16]
    if bwav.FORMAT_OPUS in collection.codecs:
        found.append(bwav.FORMAT_OPUS)
    return found


def encode_recording(
    like: bytes,
    source: AudioSource,
    *,
    loop: Loop = True,
    codec: SampleFormat | int | None = None,
    quality: Quality = Quality.CONSOLE,
) -> Recording:
    """Encode audio like an existing recording. Touches no archive.

    Args:
        like: The full BWAV being replaced. Its channel layout is kept, and its codec unless codec is given.
        loop: True keeps the source's loop. False disables it. A pair gives exclusive sample bounds.
        codec: A SampleFormat or BWAV codec number. None keeps like's codec.
    """
    old = bwav.read(like)
    if is_partial(old):
        raise UnsupportedError("cannot encode like a prefetch copy. Pass the full recording")
    chosen = _codec(codec, old.channels[0].codec)
    pans = [channel.pan for channel in old.channels]
    audio = _fitted(audio_of(source, loop, quality), pans)
    if chosen == bwav.FORMAT_OPUS:
        audio = resampled(audio, nxopus.RATE)
    if audio.loop is not None:
        end = audio.loop[1]
        audio = Audio([channel[:end] for channel in audio.channels], audio.sample_rate, audio.loop)
    audio.check()
    if not audio.sample_count:
        raise EditError("cannot replace a recording with silence of 0 samples")

    channels = alto_sounds.encoded_channels(audio, pans, chosen, closely=quality is Quality.BEST, bitrate=OPUS_BITRATE)
    data = bwav.write(bwav.Bwav(channels, ByteOrder.LITTLE))
    # Retail values match the decoded recording. Decoding Opus again would take long, so its source stands in.
    decoded = audio if chosen == bwav.FORMAT_OPUS else alto_sounds.stream_of(bwav.read(data)).audio
    peak = max(max(max(channel, default=0), -min(channel, default=0)) for channel in decoded.channels)
    return Recording(data, audio.loop is not None, min(1.0, peak / FULL_SCALE), chosen, len(channels), measure(decoded))


def replace_recording(archive: SoundArchive, sound: StreamSound, recording: Recording) -> None:
    """Replace a sound's recording for every sound and BARS entry that plays it, as one edit.

    Raises:
        EditError: If the recording's channel count differs, or a voice line would leave DSP-ADPCM. Encode it with
            encode_recording().
    """
    collection = collection_of(archive)
    file = _file_of(sound)
    users = [user for user in archive.users(file) if isinstance(user, StreamSound)]
    if any(user.channel_count != recording.channel_count for user in users):
        raise EditError(f"cannot change the channel count of {describe(sound)}")
    table = voice_tables.table_of(collection, file)
    if table is not None and recording.codec != bwav.FORMAT_ADPCM:
        raise EditError(f"{describe(sound)} must stay DSP-ADPCM because {table} describes it")

    with archive.history.edit(f"Replace the audio of {describe(sound)}"):
        archive.replace_file_data(file, recording.data)
        if file.is_external:
            archive.set(file, external_size=len(recording.data))
        for _, entry in collection.entries_of(file):
            updated = amta.with_recording(
                entry.amta,
                loops=recording.loops,
                peak=recording.peak,
                momentary=recording.loudness.momentary_max,
                integrated=recording.loudness.integrated,
            )
            archive.history.set(entry, "amta", updated)


def replace_audio(
    archive: SoundArchive,
    sound: StreamSound,
    source: AudioSource,
    *,
    loop: Loop = True,
    sample_format: SampleFormat | int | None = None,
    quality: Quality = Quality.CONSOLE,
) -> None:
    """Encode and replace a recording in one call. Holds no lock of its own."""
    recording = encode_recording(
        recording_data(archive, sound), source, loop=loop, codec=sample_format, quality=quality
    )
    replace_recording(archive, sound, recording)


def set_loop(archive: SoundArchive, sound: StreamSound, loop: tuple[int, int] | None) -> None:
    """Change where a recording loops without encoding it again.

    An end before the last sample cuts the recording there. Opus recordings can only loop to their end.
    """
    collection = collection_of(archive)
    file = _file_of(sound)
    data = recording_data(archive, sound)
    looped = _looped(bwav.read(data), loop)
    if looped is None:
        return
    # The loop changes how the integrated loudness pads its last blocks. Opus would need decoding and keeps its value.
    recording = bwav.read(looped)
    loudness = Loudness(None, None)
    if recording.channels[0].codec != bwav.FORMAT_OPUS:
        loudness = measure(alto_sounds.stream_of(recording).audio)
    with archive.history.edit(f"Change the loop of {describe(sound)}"):
        archive.replace_file_data(file, looped)
        if file.is_external:
            archive.set(file, external_size=len(looped))
        for _, entry in collection.entries_of(file):
            updated = amta.with_recording(
                entry.amta,
                loops=loop is not None,
                peak=None,
                momentary=loudness.momentary_max,
                integrated=loudness.integrated,
            )
            archive.history.set(entry, "amta", updated)


def set_markers(archive: SoundArchive, sound: StreamSound, markers: Sequence[amta.Marker]) -> None:
    """Move a recording's markers in every BARS entry of it that has those markers, as one edit.

    Interactive music jumps between markers, so they suit moving after the audio is replaced. Their IDs and names stay.

    Raises:
        EditError: If no entry has the markers, or one lies outside the recording.
    """
    collection = collection_of(archive)
    file = _file_of(sound)
    names = [(marker.id, marker.name) for marker in markers]
    entries = [
        entry
        for _, entry in collection.entries_of(file)
        if amta.is_version_5(entry.amta) and [(each.id, each.name) for each in amta.read(entry.amta).markers] == names
    ]
    if not entries or not markers:
        raise EditError(f"{describe(sound)} has no markers {[name for _, name in names]!r}")
    count = bwav.checked_metadata(recording_data(archive, sound)).channels[0].sample_count
    # A few retail markers lie past their recording's end. Only markers that move must fit.
    stored = amta.read(entries[0].amta).markers
    for marker, before in zip(markers, stored, strict=True):
        if marker != before and not 0 <= marker.start <= marker.start + marker.length <= count:
            raise EditError(f"marker {marker.name!r} at {marker.start} for {marker.length} is outside {count} samples")
    with archive.history.edit(f"Move the markers of {describe(sound)}"):
        for entry in entries:
            archive.history.set(entry, "amta", amta.with_markers(entry.amta, markers))


def rename_recording(archive: SoundArchive, sound: StreamSound, name: str) -> None:
    """Rename a BARS entry and its AMTA record.

    Only entries that store their full recording can be renamed. The game finds a stream file by its entry's name.
    """
    resource, entry = _entry(archive, sound)
    _check_name(resource, name, entry)
    if entry.prefetch is not None:
        raise UnsupportedError(f"cannot rename {describe(sound)} because its stream file is found by its name")

    renamed = amta.renamed(entry.amta, name)
    prefix = (sound.name or "").rpartition("/")[0]
    with archive.history.edit(f"Rename {describe(sound)} to {name!r}"):
        archive.rename(sound, f"{prefix}/{name}" if prefix else name)
        archive.history.set(entry, "amta", renamed)


def add_recording(archive: SoundArchive, resource_path: str, name: str, recording: Recording) -> StreamSound:
    """Add a recording to a BARS as a new entry that stores it, as one edit.

    The AMTA record starts as a copy of an entry with the same channel count, preferring the same BARS. Its loudness
    statistics and envelope stay as copied.

    Raises:
        EditError: If the BARS has an entry of that name or no entry to copy an AMTA record from.
    """
    collection = collection_of(archive)
    resource = next((each for each in collection.resources if each.path == resource_path), None)
    if resource is None:
        raise EditError(f"collection has no BARS resource {resource_path!r}")
    _check_name(resource, name, None)

    template = _template(collection, resource, recording.channel_count)
    record = amta.with_recording(
        amta.renamed(template, name),
        loops=recording.loops,
        peak=recording.peak,
        momentary=recording.loudness.momentary_max,
        integrated=recording.loudness.integrated,
    )
    prefixed = archive.path is not None and archive.path.is_dir()
    sound_name = f"{without_suffixes(resource.path)}/{name}" if prefixed else name
    file = SoundFile(recording.data, declared=declared_recording(archive, len(recording.data)))
    player = archive.players[0]
    sound = StreamSound(
        name=sound_name,
        file=file,
        player=player,
        channel_count=recording.channel_count,
        track_flags=(1 << ((recording.channel_count + 1) // 2)) - 1,
        user_params=[],
        sound_3d=None,
    )
    with archive.history.edit(f"Add {sound_name!r}"):
        archive.add(file)
        archive.add(sound)
        archive.history.append(resource.entries, Entry(sound, record, file, None, file.snapshot()))
    return sound


def _file_of(sound: StreamSound) -> SoundFile:
    if sound.file is None:
        raise EditError(f"{describe(sound)} has no recording")
    return sound.file


def _entry(archive: SoundArchive, sound: StreamSound) -> tuple[Resource, Entry]:
    found = collection_of(archive).entry_of(sound)
    if found is None:
        raise UnsupportedError(f"cannot rename {describe(sound)} because it's a stream file, not a BARS entry")
    return found


def _check_name(resource: Resource, name: str, entry: Entry | None) -> None:
    if not name or "/" in name or "\\" in name or "\0" in name or name in (".", ".."):
        raise EditError(f"recording name {name!r} must be a single asset name")
    hashed = bars.name_hash(name)
    for other in resource.entries:
        if other is not entry and (other.name == name or bars.name_hash(other.name) == hashed):
            raise EditError(f"{resource.path} already has an entry named {other.name!r} or with the same hash")


def _template(collection: Collection, resource: Resource, channels: int) -> bytes:
    candidates = [
        entry
        for each in [resource, *(other for other in collection.resources if other is not resource)]
        for entry in each.entries
        if entry.prefetch is None and entry.sound.channel_count == channels and amta.is_version_5(entry.amta)
    ]
    plain = next((entry for entry in candidates if not amta.read(entry.amta).markers), None)
    chosen = plain or next(iter(candidates), None)
    if chosen is None:
        raise EditError(f"no stored {channels}-channel recording to copy an AMTA record from")
    try:
        amta.renamed(chosen.amta, chosen.name)
    except UnsupportedError as error:
        raise EditError(f"the AMTA record of {chosen.name!r} can't be copied") from error
    return bytes(chosen.amta)


def _codec(codec: SampleFormat | int | None, old: int) -> int:
    if codec is None:
        return old
    if isinstance(codec, SampleFormat):
        if codec not in CODECS:
            raise UnsupportedError(f"BWAV recordings can't use {codec.value!r}, expected DSP-ADPCM, PCM16 or Opus")
        return CODECS[codec]
    if codec not in CODEC_NAMES:
        raise UnsupportedError(f"BWAV codec {codec!r} isn't supported, expected 0, 1 or 2")
    return codec


def _fitted(audio: Audio, pans: Sequence[int]) -> Audio:
    """Map audio onto channels with the given BWAV pans."""
    audio.check()
    if audio.channel_count == len(pans):
        return audio

    left = audio.channels[0]
    right = audio.channels[1] if audio.channel_count > 1 else left
    both = pcm.mix_down(audio.channels[:2]) if audio.channel_count > 1 else left
    channels: list[SampleArray] = []
    for pan in pans:
        source = both if len(pans) == 1 else left if pan in LEFT_PANS else right if pan in RIGHT_PANS else both
        channels.append(array("h", source))
    return Audio(channels, audio.sample_rate, audio.loop)


def _looped(recording: bwav.Bwav, loop: tuple[int, int] | None) -> bytes | None:
    """Return the recording with a new loop, None if the loop is unchanged."""
    first = recording.channels[0]
    if loop == first.loop:
        return None
    count = first.sample_count
    if loop is not None:
        start, end = loop
        if not 0 <= start < end <= count:
            raise EditError(f"loop {loop!r} is outside the recording's {count} samples")
        if end < count and first.codec == bwav.FORMAT_OPUS:
            raise UnsupportedError("opus recordings can only loop to their end")
        count = end

    channels = []
    for channel in recording.channels:
        samples = (
            channel.samples[: bwav.sample_size(channel.codec, count)]
            if count < channel.sample_count
            else (channel.samples)
        )
        predictor, history1, history2 = channel.predictor, channel.history1, channel.history2
        if channel.codec == bwav.FORMAT_ADPCM:
            state = (
                dsp_adpcm.state_at(samples, channel.coefficients, loop[0])
                if loop is not None
                else dsp_adpcm.DecoderState(samples[0] if len(samples) else 0, 0, 0)
            )
            predictor, history1, history2 = state.predictor_scale, state.hist1, state.hist2
        channels.append(
            bwav.Channel(
                channel.codec,
                channel.pan,
                channel.sample_rate,
                count,
                count,
                channel.coefficients,
                samples,
                loop,
                predictor,
                history1,
                history2,
                loop_count=channel.loop_count,
                reserved=channel.reserved,
            )
        )
    return bwav.write(bwav.Bwav(channels, recording.byte_order, recording.version))
