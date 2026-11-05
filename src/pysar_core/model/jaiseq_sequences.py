"""Edit individual JAudio sequences and sound-effect entry points.

Music replacement writes a standalone sequence. Sound-effect replacement preserves the surrounding shared engine or
collection. An unreferenced tail can be reused when the same effect is edited again.

own_listing() extracts editable code for one sound. played_with() builds an unsaved engine for preview playback.
"""

import re
from dataclasses import replace
from typing import TYPE_CHECKING, NamedTuple

from pysar_core.binary import align_up
from pysar_core.errors import EditError, PysarCoreError, WriteError
from pysar_core.formats import FileKind
from pysar_core.formats.jaudio import bsc
from pysar_core.model import sources
from pysar_core.model.families import language_of_archive
from pysar_core.model.files import Serialized, SoundFile
from pysar_core.model.items import SequenceSound, describe
from pysar_core.platform import Family
from pysar_core.sequence import jaiseq
from pysar_core.sequence.commands import Command, Data
from pysar_core.sequence.jaiseq.bytecode import kept_positions, known_layout, references_of
from pysar_core.sequence.jaiseq.commands import Instruction, Item, JumpTable
from pysar_core.sequence.jaiseq.mml import START_LABEL, part_listing, part_of
from pysar_core.sequence.mml import Listing

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


def replace_jaiseq(archive: "SoundArchive", sound: SequenceSound, sequence: jaiseq.Sequence, label: str) -> None:
    """Replace a sound's own code while preserving other entries in its shared engine."""
    if label not in sequence.labels:
        raise EditError(f"sequence has no label {label!r}")

    if shares_code(archive, sound):
        _check_own(archive, sound, sequence)

    if archive.family is Family.JAUDIO2 and _is_collection(sound.file):
        from pysar_core.model.jaudio2.effects import set_effect_code

        at = _own_effect_tail(archive, sound)
        set_effect_code(archive, sound, sequence, label, at=at)
        return

    if archive.family is Family.JAUDIO1 and _replace_effect(archive, sound, sequence, label):
        return

    _replace_music(archive, sound, sequence, label)


def own_listing(archive: "SoundArchive", sound: SequenceSound) -> Listing:
    """List only the code reachable from a shared sound-effect entry. Music uses its complete sequence."""
    sequence, start, _ = sources.own_code_of(archive, sound)
    if isinstance(sequence, jaiseq.Sequence) and shares_code(archive, sound):
        positions = kept_positions(sequence)
        part = part_of(sequence, start, positions)
        return part_listing(sequence, start, part, positions)

    listing: Listing = language_of_archive(archive).listing(sequence)
    return listing


def own_entry(archive: "SoundArchive", sound: SequenceSound) -> str | None:
    """Return a label accepted by the sound's editable listing or None when no entry can be identified."""
    sequence, start, _ = sources.own_code_of(archive, sound)
    if not isinstance(sequence, jaiseq.Sequence):
        return None

    names = [
        f"::{name}" if name.startswith("_") else name for name, command in sequence.labels.items() if command is start
    ]

    if not names and shares_code(archive, sound):
        names = [_entry_name(sequence, start)]
    elif not names:
        lines = own_listing(archive, sound)
        names = _names_before(lines.text, lines.lines, sequence, start)
        if not names:
            return None

    from pysar_core.model.sequence_files import sequence_start

    try:
        own = sequence_start(sound, archive)
    except PysarCoreError:
        own = None

    if own in names:
        return own

    stored = [name.removeprefix("::") for name in names if not name.startswith("_") or name.startswith("::")]
    return stored[0] if stored else names[0]


def _entry_name(sequence: jaiseq.Sequence, start: Command) -> str:
    name = START_LABEL
    if name not in sequence.labels:
        return name

    positions = kept_positions(sequence)
    part = set(part_of(sequence, start, positions))
    taken = {label for label, command in sequence.labels.items() if command in part}
    while name in taken:
        name += "_"

    return name


def _names_before(text: str, lines: list[int], sequence: jaiseq.Sequence, start: Command) -> list[str]:
    place = kept_positions(sequence).get(start)
    if place is None or place >= len(lines):
        return []

    rows = text.split("\n")
    line = lines[place] - 1
    names: list[str] = []
    while line >= 1:
        row = rows[line - 1]
        if not row.rstrip().endswith(":") or row.startswith(" "):
            break

        names.insert(0, row.strip()[:-1])
        line -= 1

    return names


def shares_code(archive: "SoundArchive", sound: SequenceSound) -> bool:
    """Identify effects whose code lives inside a shared JAudio engine or collection."""
    if archive.family is Family.JAUDIO2:
        return _is_collection(sound.file)

    if archive.family is not Family.JAUDIO1:
        return False

    from pysar_core.model.jaudio1.ids import place_of

    found = place_of(archive, sound)
    return found is not None and found.is_effect


def _check_own(archive: "SoundArchive", sound: SequenceSound, code: jaiseq.Sequence) -> None:
    first = code.commands[0] if code.commands else None
    whole = isinstance(first, Data) and bytes(first.data[: len(bsc.MAGIC)]) == bsc.MAGIC
    table = _category_table(archive, sound)
    if table is not None and len(table.targets) > 1:
        size = len(table.targets)
        whole = whole or any(isinstance(item, JumpTable) and len(item.targets) == size for item in code.commands)

    if whole:
        raise EditError(
            f"cannot replace {describe(sound)} with its whole shared file. Supply only the sound's own code"
        )


def _category_table(archive: "SoundArchive", sound: SequenceSound) -> JumpTable | None:
    if archive.family is not Family.JAUDIO1:
        return None

    from pysar_core.model.jaudio1.ids import place_of
    from pysar_core.model.jaudio1.layout import layout_of
    from pysar_core.model.jaudio1.sequences import se_engine

    found = place_of(archive, sound)
    layout = layout_of(archive)
    if found is None or not found.is_effect or layout is None:
        return None

    try:
        tables = se_engine(archive, layout, sound).tables
    except PysarCoreError:
        return None

    return tables[found.category] if found.category < len(tables) else None


def _own_effect_tail(archive: "SoundArchive", sound: SequenceSound) -> int | None:
    collection = sound.file
    opened = _opened_collection(archive, collection)
    if opened is None or not isinstance(collection, SoundFile):
        return None

    try:
        stored = bsc.read(Serialized().data(collection))
        first_end = bsc.code_end(bsc.read(opened))
        sequence, start = sources.code_of(archive, sound)
    except PysarCoreError:
        return None

    if not isinstance(sequence, jaiseq.Sequence):
        return None

    end = bsc.code_end(stored)
    laid_out = known_layout(sequence)
    offsets = laid_out[2] if laid_out is not None else jaiseq.command_offsets(sequence)
    part = set(part_of(sequence, start))
    places = [place for place, item in enumerate(sequence.commands) if item in part]
    if not places:
        return None

    first = offsets[places[0]]
    after = places[-1] + 1
    last = offsets[after] if after < len(offsets) else len(stored.data)
    inside = range(places[0], after)
    if first < align_up(first_end, bsc.PLACE_ALIGNMENT) or end - last >= bsc.PLACE_ALIGNMENT:
        return None

    if any(sequence.commands[place] not in part for place in inside):
        return None

    others = (
        each
        for each in archive.sounds
        if each is not sound and isinstance(each, SequenceSound) and each.file is collection
    )
    if any(first <= each.start_offset < end for each in others):
        return None

    outside = (item for item in sequence.commands if item not in part)
    if any(target in part for item in outside for target in references_of(item)):
        return None

    return first


def _opened_collection(archive: "SoundArchive", collection: object) -> bytes | None:
    from pysar_core.model.jaudio2.layout import layout_of

    layout = layout_of(archive)
    found = (
        command.data
        for command, file in (layout.all_commands() if layout is not None else ())
        if file is collection and command.data is not None
    )
    data = next(found, None)
    return None if data is None else bytes(data)


def _is_collection(file: object) -> bool:
    return isinstance(file, SoundFile) and file.kind is FileKind.SEQUENCE_COLLECTION


def _replace_music(archive: "SoundArchive", sound: SequenceSound, sequence: jaiseq.Sequence, label: str) -> None:
    file = sound.file
    if not isinstance(file, SoundFile):
        raise EditError(f"cannot replace the code of {describe(sound)} without a sequence file")

    if not sequence.commands or sequence.commands[0] is not sequence.labels[label]:
        raise EditError(f"cannot play {describe(sound)} from label {label!r}: the label must precede the first item")

    data = _encoded(sequence, sound)
    shared = any(
        other is not sound and other.file is file for other in archive.sounds if isinstance(other, SequenceSound)
    )
    with archive.history.edit(f"Replace the sequence of {describe(sound)}"):
        if shared and archive.family is Family.JAUDIO2:
            from pysar_core.model.jaudio2.sequence_archive import new_sequence_file

            new = new_sequence_file(archive, data, _free_name(archive, sound))
            archive.add(new)
            archive.set(sound, file=new, start_offset=0)
        else:
            archive.replace_file_data(file, data)
            if sound.start_offset != 0:
                archive.set(sound, start_offset=0)


def _free_name(archive: "SoundArchive", sound: SequenceSound) -> str:
    name = re.sub(r"[^A-Za-z0-9_]", "_", sound.name or "").lower() or "sequence"
    taken = {
        str(file.external_path).rsplit("/", 1)[-1].split(".", 1)[0]
        for file in archive.files
        if file.external_path is not None
    }
    found, number = name, 2
    while found in taken:
        found = f"{name}_{number}"
        number += 1

    return found


def _encoded(sequence: jaiseq.Sequence, sound: SequenceSound) -> bytes:
    try:
        data, _ = jaiseq.encode(sequence)
    except WriteError as error:
        raise EditError(f"cannot encode replacement code for {describe(sound)}") from error

    return data


def _replace_effect(archive: "SoundArchive", sound: SequenceSound, sequence: jaiseq.Sequence, label: str) -> bool:
    grown = _engine_with(archive, sound, sequence, label)
    if grown is None:
        return False

    file = sound.file
    assert isinstance(file, SoundFile)
    with archive.history.edit(f"Give {describe(sound)} new code"):
        archive.replace_file_data(file, _encoded(grown, sound))

    return True


class Played(NamedTuple):
    """An unsaved sequence prepared for playback.

    Attributes:
        first: Position of the replacement code within the combined command list.
    """

    sequence: jaiseq.Sequence
    start: str
    first: int


def played_with(archive: "SoundArchive", sound: SequenceSound, code: jaiseq.Sequence, label: str) -> Played:
    """Build preview code without changing the archive. JAudio1 effects retain their engine dispatcher."""
    grown = _engine_with(archive, sound, code, label) if archive.family is Family.JAUDIO1 else None
    if grown is None:
        return Played(code, label, 0)

    original, start = sources.code_of(archive, sound)
    found = (name for name, command in original.labels.items() if command is start and name in grown.labels)
    name = next(found, None)
    if name is None:
        raise EditError(f"cannot preview {describe(sound)}: its engine start has no label")

    return Played(grown, name, len(grown.commands) - len(code.commands))


def _engine_with(
    archive: "SoundArchive", sound: SequenceSound, code: jaiseq.Sequence, label: str
) -> jaiseq.Sequence | None:
    from pysar_core.model.jaudio1.ids import place_of
    from pysar_core.model.jaudio1.layout import layout_of
    from pysar_core.model.jaudio1.sequences import se_engine

    found = place_of(archive, sound)
    layout = layout_of(archive)
    if found is None or not found.is_effect or layout is None:
        return None

    try:
        engine = se_engine(archive, layout, sound)
    except PysarCoreError as error:
        raise EditError(f"cannot read the SE engine for {describe(sound)}") from error

    tables = engine.tables
    table = tables[found.category] if found.category < len(tables) else None
    if table is None or not 0 <= found.index < len(table.targets):
        raise EditError(f"cannot find an SE engine entry for {describe(sound)}")

    return with_effect_code(engine.sequence, table, found.index, code, label)


def with_effect_code(
    engine: jaiseq.Sequence, table: JumpTable, index: int, code: jaiseq.Sequence, label: str
) -> jaiseq.Sequence:
    """Replace one engine-table entry without mutating the original sequence.

    Reference-bearing commands are cloned before remapping targets. This preserves cycles and shared dispatcher targets.
    An unreferenced tail belonging to the replaced entry is removed before the new code is appended.
    """
    items = list(engine.commands)
    old = _own_tail(engine, table, index)
    if old:
        del items[-len(old) :]

    moved: dict[Item, Item] = {item: replace(item) for item in items if isinstance(item, Instruction | JumpTable)}
    for copied in moved.values():
        if isinstance(copied, Instruction):
            copied.operands = tuple(
                moved.get(operand, operand) if isinstance(operand, Command | Data | JumpTable) else operand
                for operand in copied.operands
            )
        elif isinstance(copied, JumpTable):
            copied.targets = [_moved(target, moved) for target in copied.targets]

    grown = moved[table]
    assert isinstance(grown, JumpTable)
    grown.targets[index] = code.labels[label]
    items = [moved.get(item, item) for item in items]

    labels = {name: _moved(command, moved) for name, command in engine.labels.items()}
    return jaiseq.Sequence([*items, *code.commands], labels, engine.dialect)


def _moved(command: Command, moved: dict[Item, Item]) -> Command:
    found = moved.get(command, command)
    assert isinstance(found, Command)
    return found


def _own_tail(engine: jaiseq.Sequence, table: JumpTable, index: int) -> list[Item]:
    entry = table.targets[index]
    if any(target is entry for place, target in enumerate(table.targets) if place != index):
        return []

    part = part_of(engine, entry)
    commands = engine.commands
    tail = commands[-len(part) :] if part else []
    if not part or any(mine is not theirs for mine, theirs in zip(tail, part, strict=True)):
        return []

    inside = set(part)
    if inside & set(engine.labels.values()):
        return []

    for item in commands[: -len(part)]:
        if item is table:
            continue

        if any(target in inside for target in references_of(item)):
            return []

    return part
