"""Share playback bytecode among sounds that use the same sequence.

shared_code() returns SEQ objects and caches JaiSeq bytecode layouts. Large SE collections can have thousands of
entry points in one file. Their players reuse one layout until the decoded sequence or archive revision changes.

Cache bookkeeping is locked for concurrent playback and timing. History
references are weak because an edit of the archive's own settings keeps the
archive in its history.
"""

import threading
import weakref
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from pysar_core.model.files import StoredFile
from pysar_core.model.history import History
from pysar_core.model.items import SequenceSound
from pysar_core.sequence.jaiseq import Bytecode
from pysar_core.sequence.jaiseq import Sequence as JaiSequence
from pysar_core.sequence.languages import AnySequence, PlayedCode

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


MAX_CACHED_FILES = 16


_lock = threading.Lock()


@dataclass(eq=False, slots=True)
class _SequenceLayouts:
    history: "weakref.ref[History]"
    revision: int

    files: dict[int, tuple[StoredFile, JaiSequence, Bytecode]] = field(default_factory=dict)


_layouts: "weakref.WeakKeyDictionary[SoundArchive, _SequenceLayouts]" = weakref.WeakKeyDictionary()


def shared_code(archive: "SoundArchive", sound: SequenceSound, sequence: AnySequence) -> PlayedCode:
    """Return playback code for a shared read-only sequence.

    Args:
        sequence: The decoded object returned by sources.code_of(). Callers must not mutate it.
    """
    if not isinstance(sequence, JaiSequence):
        return sequence

    file = sound.file
    kept = _cached_layouts(archive)
    if file is None or kept is None:
        return Bytecode(sequence)

    files = kept.files
    with _lock:
        found = files.pop(id(file), None)
        if found is not None:
            files[id(file)] = found

    if found is not None and found[0] is file and found[1] is sequence:
        return found[2]

    code = Bytecode(sequence)
    with _lock:
        files[id(file)] = (file, sequence, code)
        while len(files) > MAX_CACHED_FILES:
            del files[next(iter(files))]

    return code


def _cached_layouts(archive: "SoundArchive") -> _SequenceLayouts | None:
    history = archive.history
    if history.editing:
        return None

    kept = _layouts.get(archive)
    if kept is None or not _describes(kept, history):
        kept = _SequenceLayouts(weakref.ref(history), history.revision)
        _layouts[archive] = kept

    return kept


def _describes(kept: _SequenceLayouts, history: History) -> bool:
    return kept.history() is history and kept.revision == history.revision
