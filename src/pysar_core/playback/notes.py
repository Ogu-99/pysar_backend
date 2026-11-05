"""Render individual bank instruments for auditioning.

note_renderer() creates a controllable note. render_note() collects its audio and release tail.
JAudio banks use a short SEQ program with their own instruments and console rendering settings.
"""

import math

from pysar_core.codec.audio import Audio
from pysar_core.errors import NotFoundError
from pysar_core.model import SoundArchive, sources
from pysar_core.model.families import sound_system
from pysar_core.model.items import Bank, describe
from pysar_core.opening import ArchiveWrapper, model_of
from pysar_core.platform import Family
from pysar_core.rendering import SequenceRenderer, render_to_end
from pysar_core.rendering.audio import DEFAULT_TAIL_SECONDS
from pysar_core.sequence.bytecode import Sequence as Code
from pysar_core.sequence.clocks import SECONDS_PER_MINUTE
from pysar_core.sequence.commands import Encoding, Note, Opcode, Simple
from pysar_core.sequence.dialect import DIALECTS
from pysar_core.sequence.dialect import WII as WII_DIALECT
from pysar_core.sequence.playing import DEFAULT_TEMPO, DEFAULT_TIMEBASE
from pysar_core.sequence.tracks import MAX_VELOCITY

TICKS_PER_SECOND = DEFAULT_TEMPO * DEFAULT_TIMEBASE / SECONDS_PER_MINUTE
NOTE_LABEL = "NOTE"


# JAudio instruments use their console renderer. A short SEQ program only supplies note timing.
NOTE_DIALECTS = {**DIALECTS, Family.JAUDIO1: WII_DIALECT, Family.JAUDIO2: WII_DIALECT}


def note_renderer(
    archive: SoundArchive | ArchiveWrapper,
    bank: Bank | str,
    *,
    program: int,
    key: int,
    velocity: int = MAX_VELOCITY,
    seconds: float | None = None,
) -> SequenceRenderer:
    """Create a renderer for one instrument note.

    Args:
        seconds: Note duration before release. None holds the note until playback stops.

    Raises:
        NotFoundError: If the bank has no instrument for the requested note.
    """
    if seconds is not None and (not math.isfinite(seconds) or seconds < 0):
        raise ValueError(f"note duration must be finite and nonnegative, got {seconds!r}")

    archive = model_of(archive)
    selected_bank = sources.find_bank(archive, bank)
    instruments = sources.instruments_of(archive, selected_bank)
    if instruments.find(program, key, velocity) is None:
        raise NotFoundError(
            f"no instrument for program {program} at key {key} and velocity {velocity} in {describe(selected_bank)}"
        )

    # Indefinite auditioning uses the longest encodable note. Playback controls release it.
    length = Encoding.VARIABLE_LENGTH.maximum
    if seconds is not None:
        length = max(1, round(seconds * TICKS_PER_SECOND))

    note = Note(key, velocity, length)
    commands = [Simple(Opcode.PRG, program), note, Simple(Opcode.FIN)]
    family = archive.family
    code = Code(list(commands), {NOTE_LABEL: commands[0]}, NOTE_DIALECTS[family])
    system = sound_system(archive)
    return SequenceRenderer(code, NOTE_LABEL, instruments, system=system, look_ahead=False)


def render_note(
    archive: SoundArchive | ArchiveWrapper,
    bank: Bank | str,
    *,
    program: int,
    key: int,
    velocity: int = MAX_VELOCITY,
    seconds: float,
    tail_seconds: float = DEFAULT_TAIL_SECONDS,
) -> Audio:
    """Render one note and its release tail.

    Args:
        seconds: Duration before releasing the note.
        tail_seconds: Maximum time to render the release tail.
    """
    renderer = note_renderer(archive, bank, program=program, key=key, velocity=velocity, seconds=seconds)
    return render_to_end(renderer, tail_seconds=tail_seconds)
