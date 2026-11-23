"""Read and write JAudio chord and scale tables.

read() loads the CIT layout used by Super Mario Galaxy. scale_names() translates stored scale notes to names.
write() keeps the chord table and scale pairs in that layout.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field

from pysar_core.binary import BinaryReader, Buffer, align_up
from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.platform import ByteOrder

MAGIC = b"CITS"

HEADER_FORMAT = "I4sIHH"
HEADER_SIZE = 0x10
OFFSET_SIZE = 4
CHORD_SIZE = 8
CHORD_NOTES = 4
ADDED_NOTES = 3
SCALE_SIZE = 12
PAIR_SIZE = 8
ALIGNMENT = 0x20
NO_NOTE = 0x7F
OCTAVE = 12
NOTE_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")

QUALITIES: dict[tuple[int, ...], str] = {
    (0, 4, 7): "",
    (0, 3, 7): "m",
    (0, 3, 6): "dim",
    (0, 4, 8): "aug",
    (0, 5, 7): "sus4",
    (0, 2, 7): "sus2",
    (0, 4, 7, 10): "7",
    (0, 4, 7, 11): "maj7",
    (0, 3, 7, 10): "m7",
    (0, 3, 7, 11): "m(maj7)",
    (0, 3, 6, 10): "m7b5",
    (0, 3, 6, 9): "dim7",
    (0, 4, 7, 9): "6",
    (0, 3, 7, 9): "m6",
    (0, 5, 7, 10): "7sus4",
    (0, 4, 7, 2): "add9",
    (0, 3, 7, 2): "madd9",
}


@dataclass(frozen=True, slots=True)
class Chord:
    bass: int
    notes: tuple[int, int, int, int]
    added: tuple[int, int, int]

    @property
    def root(self) -> int:
        return self.notes[0]

    @property
    def name(self) -> str:
        notes = [note for note in self.notes if note != NO_NOTE]
        if not notes:
            return "No chord"
        root, quality = notes[0], None
        for first in (notes[0], *notes[1:]):
            steps = tuple(sorted((note - first) % OCTAVE for note in notes))
            quality = QUALITIES.get(steps)
            if quality is None:
                quality = QUALITIES.get(_ordered(notes, first))
            if quality is not None:
                root = first
                break

        name = _note_name(root)
        if quality is None:
            others = " ".join(_note_name(note) for note in notes[1:])
            name = f"{name} ({others})" if others else name
        else:
            name += quality

        if self.bass not in (NO_NOTE, root):
            name += f"/{_note_name(self.bass)}"

        return name


@dataclass(frozen=True, slots=True)
class ScalePair:
    up: tuple[int, ...]
    down: tuple[int, ...]


@dataclass(slots=True)
class Cit:
    chords: list[Chord] = field(default_factory=list)
    scales: list[ScalePair] = field(default_factory=list)


def is_cit(data: Buffer) -> bool:
    return bytes(data[4:8]) == MAGIC


def _ordered(notes: list[int], root: int) -> tuple[int, ...]:
    start = notes.index(root)
    return tuple((note - root) % OCTAVE for note in notes[start:] + notes[:start])


def _note_name(note: int) -> str:
    return NOTE_NAMES[note % OCTAVE] if note != NO_NOTE else "-"


def scale_names(scale: Sequence[int]) -> str:
    return " ".join(_note_name(note) for note in scale if note != NO_NOTE)


def read(data: Buffer) -> Cit:
    if not is_cit(data):
        raise FormatError("not a CIT: it doesn't have CITS at 4", code="bad-magic", where="the file header")

    reader = BinaryReader(data, ByteOrder.BIG)
    _, _, size, chord_count, pair_count = reader.unpack_at(0, HEADER_FORMAT)
    if size > reader.size:
        raise FormatError("the CIT is shorter than its header says", code="truncated")

    offsets = reader.unpack_at(HEADER_SIZE, f"{chord_count + pair_count}I")
    table = Cit()
    for offset in offsets[:chord_count]:
        notes = tuple(reader.bytes_at(offset, CHORD_SIZE))
        table.chords.append(Chord(notes[0], notes[1:5], notes[5:8]))  # type: ignore[arg-type]

    for offset in offsets[chord_count:]:
        up, down = reader.unpack_at(offset, "II")
        pair = ScalePair(tuple(reader.bytes_at(up, SCALE_SIZE)), tuple(reader.bytes_at(down, SCALE_SIZE)))
        table.scales.append(pair)

    if write(table) != bytes(data):
        raise UnsupportedError("cits laid out otherwise than Super Mario Galaxy's aren't supported")

    return table


def write(table: Cit) -> bytes:
    chord_count, pair_count = len(table.chords), len(table.scales)
    place = HEADER_SIZE + OFFSET_SIZE * (chord_count + pair_count)
    offsets = []
    body = bytearray()
    for chord in table.chords:
        offsets.append(place + len(body))
        body += bytes((chord.bass, *chord.notes, *chord.added))

    for pair in table.scales:
        start = place + len(body)
        offsets.append(start)
        up, down = start + PAIR_SIZE, start + PAIR_SIZE + SCALE_SIZE
        body += up.to_bytes(4, "big") + down.to_bytes(4, "big")
        body += _scale(pair.up) + _scale(pair.down)

    size = place + len(body)
    header = b"".join(
        (bytes(4), MAGIC, size.to_bytes(4, "big"), chord_count.to_bytes(2, "big"), pair_count.to_bytes(2, "big"))
    )
    stored = b"".join(offset.to_bytes(4, "big") for offset in offsets)
    data = header + stored + bytes(body)
    return data.ljust(align_up(len(data), ALIGNMENT), b"\0")


def _scale(notes: Sequence[int]) -> bytes:
    if len(notes) != SCALE_SIZE:
        raise FormatError(f"a scale of a CIT has {SCALE_SIZE} notes", code="bad-count")

    return bytes(notes)
