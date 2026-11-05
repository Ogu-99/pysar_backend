"""Change an archive sound between sequence and wave or stream playback.

change_kind() preserves the sound ID and shared settings. It reuses a single wave when possible.
Other sounds are rendered before conversion. File placement and sound-set updates belong to the same undoable edit.

Original files remain unless remove_unused is requested. JAudio sound IDs encode their kind and cannot change in place.
"""

from collections.abc import Sequence

from pysar_core.convert.encoding import SampleFormat, sample_format_code
from pysar_core.errors import EditError, UnsupportedError
from pysar_core.filesystem import StrPath
from pysar_core.kind_changes import making, new_sounds, placing
from pysar_core.model import SoundArchive, cleanup, sources
from pysar_core.model.external_files import ExternalFiles
from pysar_core.model.items import Group, SequenceSound, Sound, StreamSound, WaveSound, describe, kind_name
from pysar_core.model.limits import make_room
from pysar_core.model.stream_info import update_stream_info
from pysar_core.platform import Family

FIXED_KIND_FAMILIES = frozenset({Family.JAUDIO1, Family.JAUDIO2})

KINDS: dict[str, type[Sound]] = {"sequence": SequenceSound, "wave": WaveSound, "stream": StreamSound}


def change_kind(
    archive: SoundArchive,
    sound: Sound | str | int,
    kind: type[Sound],
    *,
    directory: ExternalFiles | StrPath | None = None,
    path: str | None = None,
    groups: Sequence[Group] | None = None,
    sample_format: SampleFormat | int | None = None,
    remove_unused: bool = False,
) -> Sound:
    """Replace a sound with another playback kind in one undoable edit.

    A sound already using kind is returned unchanged.

    Args:
        path: Relative filename for a new stream. None chooses a free name in the stream folder.
        groups: Groups that receive new files. None uses the old file's groups.
        remove_unused: Remove files made unused by this edit. Previously unused files remain.

    Raises:
        UnsupportedError: If changing the sound kind would invalidate a JAudio sound ID.
    """
    old = sources.find_sound(archive, sound)
    if kind not in KINDS.values():
        raise EditError(f"unsupported sound kind {kind!r}: expected sequence, wave or stream")

    if type(old) is kind:
        return old

    if archive.family in FIXED_KIND_FAMILIES:
        raise UnsupportedError(
            f"cannot change {describe(old)} to {kind_name(kind)} in place: JAudio sound IDs encode their kind"
        )

    played, volume = making.what_to_play(archive, old, target=archive, kind=kind, directory=directory)
    if groups is None:
        file = old.file
        groups = [] if file is None or file.is_external else archive.groups_of(file)

    # Cleanup removes only resources made unused by this edit.
    already_unused = cleanup.find_unused(archive) if remove_unused else None
    code = sample_format_code(sample_format, archive.target)
    encoding = new_sounds.Encoding(code, path)
    with archive.history.edit(f"Make {describe(old)} a {kind_name(kind)}"):
        new = making.new_sound(old, archive, kind, played, volume, encoding)
        for group in groups:
            for new_file in new.files:
                archive.add_to_group(group, new_file)

        placing.put_in_place(archive, old, new.sound)
        if isinstance(new.sound, StreamSound) and new.stream is not None:
            update_stream_info(archive, new.sound, new.stream)

        make_room(archive, new.sound)

        if already_unused is not None:
            cleanup.remove_unused(archive, keep=already_unused)

    return new.sound


__all__ = ["KINDS", "change_kind"]
