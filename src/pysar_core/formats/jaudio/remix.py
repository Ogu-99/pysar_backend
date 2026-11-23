"""Read and write JAudio remix tables.

read() loads the supported remix records used by game music control. write() serializes those records in their stored
order. Sequence interpretation remains in the game_audio and sequence packages.
"""

from dataclasses import dataclass, field

from pysar_core.binary import BinaryReader, Buffer
from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.platform import ByteOrder

NO_KEY = 0xFFFFFFFF
COUNT_SIZE = 4
KEY_FORMAT = "IIII"
KEY_SIZE = 16

BANK_SHIFT = 8
BYTE = 0xFF


@dataclass(frozen=True, slots=True)
class RemixKey:
    key: int
    velocity: int
    length: int
    delay: int

    @property
    def plays(self) -> bool:
        return self.key != NO_KEY


@dataclass(slots=True)
class RemixTrack:
    instrument: int = 0
    keys: list[RemixKey] = field(default_factory=list)

    @property
    def bank(self) -> int:
        return self.instrument >> BANK_SHIFT & BYTE

    @property
    def program(self) -> int:
        return self.instrument & BYTE


@dataclass(slots=True)
class RemixMelody:
    note_values: list[int] = field(default_factory=list)
    tracks: list[RemixTrack] = field(default_factory=list)

    @property
    def note_count(self) -> int:
        return len(self.note_values)


@dataclass(slots=True)
class Brs:
    melodies: list[RemixMelody] = field(default_factory=list)


def read(data: Buffer) -> Brs:
    reader = BinaryReader(data, ByteOrder.BIG)
    if reader.size < COUNT_SIZE:
        raise FormatError("the BRS is shorter than its header", code="truncated", where="the file header")

    count = reader.u32_at(0)
    remix = Brs()
    for offset in reader.unpack_at(COUNT_SIZE, f"{count}I"):
        remix.melodies.append(_melody(reader, offset))

    if write(remix) != bytes(data):
        raise UnsupportedError("brss laid out otherwise than Super Mario Galaxy's aren't supported")

    return remix


def _melody(reader: BinaryReader, offset: int) -> RemixMelody:
    track_count, note_count = reader.unpack_at(offset, "II")
    place = offset + 8
    melody = RemixMelody(list(reader.unpack_at(place, f"{note_count}I")))
    place += 4 * note_count
    for _ in range(track_count):
        track = RemixTrack(reader.u32_at(place))
        place += 4
        for _ in range(note_count):
            track.keys.append(RemixKey(*reader.unpack_at(place, KEY_FORMAT)))
            place += KEY_SIZE

        melody.tracks.append(track)

    return melody


def write(remix: Brs) -> bytes:
    bodies = [_melody_bytes(melody) for melody in remix.melodies]
    place = COUNT_SIZE + 4 * len(bodies)
    offsets = []
    for body in bodies:
        offsets.append(place)
        place += len(body)

    head = len(bodies).to_bytes(4, "big")
    head += b"".join(offset.to_bytes(4, "big") for offset in offsets)
    return head + b"".join(bodies)


def _melody_bytes(melody: RemixMelody) -> bytes:
    parts = [
        len(melody.tracks).to_bytes(4, "big"),
        melody.note_count.to_bytes(4, "big"),
        *(value.to_bytes(4, "big") for value in melody.note_values),
    ]
    for track in melody.tracks:
        if len(track.keys) != melody.note_count:
            raise FormatError("every track of a remix melody has a key per note", code="bad-count")

        parts.append(track.instrument.to_bytes(4, "big"))
        for key in track.keys:
            values = (key.key, key.velocity, key.length, key.delay)
            parts.extend(value.to_bytes(4, "big") for value in values)

    return b"".join(parts)
