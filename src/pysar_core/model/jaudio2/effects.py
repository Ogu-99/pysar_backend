"""Edit sequence code inside a JAudio2 sound-effect collection.

Sound effects share one code block. Edits append replacement code or reuse an existing tail.
Other effects keep their code and start offsets.
"""

from typing import TYPE_CHECKING

from pysar_core.errors import EditError, WriteError
from pysar_core.formats.jaudio import bsc
from pysar_core.model.files import Serialized, SoundFile
from pysar_core.model.items import SequenceSound, describe
from pysar_core.model.jaudio2.layout import Layout, layout_of
from pysar_core.model.jaudio2.storing import effects_section
from pysar_core.sequence import jaiseq
from pysar_core.sequence.commands import Data

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


def set_effect_code(
    archive: "SoundArchive", sound: SequenceSound, code: jaiseq.Sequence, label: str, *, at: int | None = None
) -> None:
    """Store replacement code and point the selected effect at a label.

    Args:
        code: Replacement code for this effect. Other effects retain their current start offsets.
        at: Byte offset of the replacement code. None appends after the existing code.

    Raises:
        EditError: If the sound is outside the effects table or its code cannot be encoded.
    """
    layout = layout_of(archive)
    collection = sound.file
    if layout is None or not isinstance(collection, SoundFile):
        raise EditError(f"cannot replace code of {describe(sound)} without a sound-effect collection")

    groups = _groups(archive, layout)
    if not any(any(each is sound for each in group) for group in groups):
        raise EditError(f"cannot replace code of {describe(sound)} outside a sound-effect group")

    if label not in code.labels:
        raise EditError(f"cannot replace code of {describe(sound)}: label {label!r} is missing")

    stored = bsc.read(Serialized().data(collection))
    base = bsc.code_start(stored) if at is None else at
    placed = jaiseq.Sequence([Data(bytes(base)), *code.commands], dict(code.labels))
    placed.dialect = code.dialect
    try:
        data, labels = jaiseq.encode(placed)
    except WriteError as error:
        raise EditError(f"cannot lay out code for {describe(sound)}") from error

    start = labels[label]
    starts = [[start if each is sound else each.start_offset for each in group] for group in groups]
    made = bsc.with_code(stored, data[base:], starts, at=at)
    with archive.history.edit(f"Give {describe(sound)} new code"):
        archive.replace_file_data(collection, bytes(made.data))
        archive.set(sound, start_offset=start)


def effect_starts(archive: "SoundArchive") -> list[list[int]]:
    layout = layout_of(archive)
    if layout is None:
        return []

    return [[each.start_offset for each in group] for group in _groups(archive, layout)]


def _groups(archive: "SoundArchive", layout: Layout) -> list[list[SequenceSound]]:
    section = effects_section(layout)
    if section is None:
        return []

    groups = []
    for sound_set in archive.sound_sets:
        if any(each is sound_set for each in section.sets):
            sounds = sound_set.sounds
            groups.append([each for each in sounds if isinstance(each, SequenceSound)])

    return groups
