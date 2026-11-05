from typing import TYPE_CHECKING

from pysar_core.binary import Buffer
from pysar_core.errors import PysarCoreError, WriteError
from pysar_core.formats import FileKind
from pysar_core.formats.nitro import ssar
from pysar_core.formats.nitro.sdat import SeqParam
from pysar_core.formats.nitro.ssar import SNDSeqArcSeqInfo, Ssar
from pysar_core.model.edit_checks import contains
from pysar_core.model.files import Serialized, SoundFile
from pysar_core.model.items import SequenceSound, Sound, SoundSet, describe
from pysar_core.model.nitro.tables import Tables
from pysar_core.sequence.bytecode import alloctrack_at, encode_command
from pysar_core.sequence.commands import FIRST_TRACK, AllocTrack
from pysar_core.sequence.dialect import NITRO
from pysar_core.versions import Version

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive

ALLOC_TRACK_SIZE = len(encode_command(AllocTrack(), NITRO))


def stored_start(code: Buffer, start: int, tracks: int) -> int | None:
    if not 0 <= start < len(code):
        return None

    on = start - ALLOC_TRACK_SIZE
    found = _alloctrack_at(code, on) if on >= 0 else None
    if found is not None:
        command, end = found
        if end == start and command.tracks | FIRST_TRACK == tracks:
            return on

    # An alloctrack at start would still run, changing the requested tracks.
    if tracks == FIRST_TRACK and _alloctrack_at(code, start) is None:
        return start

    return None


def _alloctrack_at(code: Buffer, offset: int) -> tuple[AllocTrack, int] | None:
    try:
        return alloctrack_at(code, offset, NITRO)
    except PysarCoreError:
        # A candidate prefix may fall inside another command.
        return None


def sequence_archive_of(archive: "SoundArchive", sound: Sound) -> SoundSet | None:
    """Find the sound set of a sound whose file is a Nitro sequence archive."""
    file = sound.file
    if not isinstance(sound, SequenceSound) or file is None or file.is_empty:
        return None

    if file.is_external or file.kind is not FileKind.SEQUENCE_ARCHIVE:
        return None

    covering = (each for each in archive.sound_sets if contains(each.sounds, sound))
    return next(covering, None)


def archive_file(sound_set: SoundSet) -> SoundFile | None:
    files = {id(sound.file): sound.file for sound in sound_set.sounds}
    if not files:
        return sound_set.file

    if len(files) > 1:
        return None

    (file,) = files.values()
    return file


def sequence_archive(
    archive: "SoundArchive",
    sound_set: SoundSet,
    tables: Tables,
    serialized: Serialized,
) -> bytes | memoryview:
    file = archive_file(sound_set)
    if file is None:
        if sound_set.sounds:
            raise WriteError(f"cannot save {describe(sound_set)}: sounds must share one file")

        return ssar.write(Ssar())

    contents = file.peek_contents()
    if not isinstance(contents, Ssar):
        raise WriteError(f"cannot save {describe(sound_set)}: "
                         f"expected a sequence archive, got {type(contents).__name__}")

    code = contents.sequence_data
    table = [
        None if sound is None else _sequence_info(sound, code, tables)
        for sound in tables.sequence_archive(sound_set)
    ]
    if table == contents.sequences:
        return serialized.data(file)

    return ssar.write(Ssar(table, code, contents.version))


def rebuilt_archive(
    archive: "SoundArchive",
    sound_set: SoundSet,
    code: bytes | memoryview,
    version: Version,
) -> bytes:
    tables = Tables(archive)
    table: list[SNDSeqArcSeqInfo | None] = []
    for sound in tables.sequence_archive(sound_set):
        if sound is None:
            table.append(None)
            continue

        offset = stored_start(code, sound.start_offset, sound.track_flags)
        try:
            param = sequence_param(sound, tables)
        except WriteError:
            param = SeqParam()

        start = sound.start_offset if offset is None else offset
        table.append(SNDSeqArcSeqInfo(start, param))

    return ssar.write(Ssar(table, code, version))


def _sequence_info(
    sound: SequenceSound, code: Buffer, tables: Tables
) -> SNDSeqArcSeqInfo:
    offset = stored_start(code, sound.start_offset, sound.track_flags)
    if offset is None:
        raise WriteError(
            f"cannot save {describe(sound)} at offset {sound.start_offset!r} "
            f"with track flags {sound.track_flags:#x}: {UNSTORED_START}"
        )

    return SNDSeqArcSeqInfo(offset, sequence_param(sound, tables))


def sequence_param(sound: SequenceSound, tables: Tables) -> SeqParam:
    bank = sound.banks[0] if len(sound.banks) == 1 else None
    if bank is None or sound.player is None:
        raise WriteError(
            f"cannot save {describe(sound)}: expected one bank and a player, "
            f"got {len(sound.banks)} bank slots and {describe(sound.player)}"
        )

    return SeqParam(
        bank_no=tables.number(bank, sound),
        volume=sound.volume,
        channel_prio=sound.channel_priority,
        player_prio=sound.player_priority,
        player_no=tables.number(sound.player, sound),
    )


UNSTORED_START = (
    "starts where the DS can't start it: on the DS, a sequence reserves its "
    "tracks with an alloctrack command right before its start, or plays "
    "track 0 alone"
)
