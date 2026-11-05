"""Describe JAudio1 notes for diagnostic listings.

describe1() supplies the generation-specific text used by the shared JaiSeq listing code.
It returns None for items whose description belongs to the common instruction formatter.
"""

from pysar_core.sequence.jaiseq.commands import GATE_VOICE, Item, Note, NoteOff
from pysar_core.sequence.jaiseq.jaudio1.stored import FROM_REGISTER, KEY_FROM_REGISTER, VOICE_FROM_REGISTER, length_size

NOTED_FLAGS = 0xE0


def describe1(item: Item) -> str | None:
    if isinstance(item, Note):
        return _note(item)

    if isinstance(item, NoteOff) and item.release is not None:
        return f"voice_off {item.voice}, release {item.release}"

    return None


def _note(note: Note) -> str:
    flags = note.flags
    key = f"r{note.key}" if flags & KEY_FROM_REGISTER else str(note.key)
    velocity = _maybe_register(note.velocity)
    noted = flags & NOTED_FLAGS
    notes = [f"flags 0x{noted:02X}"] if noted else []
    if note.voice != GATE_VOICE:
        voice = str(note.voice)
        if flags & VOICE_FROM_REGISTER:
            voice = f"r{note.voice - 1}"

        text = f"voice_note {voice}, {key}, {velocity}"
    else:
        assert note.gate is not None and note.length is not None
        length = str(note.length)
        size = length_size(flags)
        if size == 1 and note.length >= FROM_REGISTER:
            length = f"r{note.length - FROM_REGISTER}"

        if size and not note.length >> 8 * (size - 1):
            notes.append(f"{size} bytes")

        gate = _maybe_register(note.gate)
        text = f"gate_note {key}, {velocity}, {gate}, {length}"

    return f"{text}  ; {', '.join(notes)}" if notes else text


def _maybe_register(value: int) -> str:
    return f"r{value - FROM_REGISTER}" if value >= FROM_REGISTER else str(value)
