"""Decode and encode Standard MIDI Files using absolute ticks.

read_midi() expands running status. write_midi() orders events by tick and supplies track end markers.
Tracks share a ticks-per-quarter-note clock. SMPTE timing and format-2 files are unsupported.
"""

from dataclasses import dataclass, field

from pysar_core.binary import BinaryReader, BinaryWriter, Buffer, view_of
from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.platform import ByteOrder

CHUNK_ID_SIZE = 4
CHUNK_HEADER_SIZE = 8
HEADER_SIZE = 6
MAX_DIVISION = 0x7FFF


DEFAULT_DIVISION = 480

FORMAT_SINGLE_TRACK = 0
FORMAT_TRACKS = 1


NOTE_OFF = 0x80
NOTE_ON = 0x90
POLY_PRESSURE = 0xA0
CONTROL_CHANGE = 0xB0
PROGRAM_CHANGE = 0xC0
CHANNEL_PRESSURE = 0xD0
PITCH_BEND = 0xE0
SYSTEM_EXCLUSIVE = 0xF0
SYSTEM_EXCLUSIVE_CONTINUED = 0xF7
META = 0xFF

STATUS_BIT = 0x80
CHANNEL_MASK = 0x0F
MESSAGE_MASK = 0xF0

ONE_DATA_BYTE = (PROGRAM_CHANGE, CHANNEL_PRESSURE)

END_OF_EXCLUSIVE = 0xF7


META_TRACK_NAME = 0x03
META_MARKER = 0x06
META_END_OF_TRACK = 0x2F
META_TEMPO = 0x51


VALUE_BITS = 7
VALUE_MASK = 0x7F
MORE_BYTES = 0x80
MAX_VARIABLE_LENGTH = 0x0FFFFFFF
MAX_VARIABLE_LENGTH_SIZE = 4


@dataclass(frozen=True, slots=True)
class Event:
    """Store a complete MIDI message at an absolute tick.

    data includes the status byte. Meta and system-exclusive messages retain their encoded payload lengths.
    """

    tick: int

    data: bytes

    @property
    def status(self) -> int:
        return self.data[0]

    @property
    def kind(self) -> int:
        return self.status & MESSAGE_MASK

    @property
    def channel(self) -> int:
        return self.status & CHANNEL_MASK

    @property
    def is_channel_message(self) -> bool:
        return self.status < SYSTEM_EXCLUSIVE

    @property
    def meta_type(self) -> int | None:
        return self.data[1] if self.status == META else None

    @property
    def body(self) -> bytes:
        """Extract a meta or system-exclusive payload.

        An existing 0xF7 terminator remains part of a system-exclusive payload.
        """
        start = 2 if self.status == META else 1
        _, start = read_variable_length(self.data, start)
        return self.data[start:]


@dataclass(slots=True)
class MidiFile:
    """Keep MIDI tracks on a shared clock.

    Args:
        division: Tick count per quarter note.
    """

    division: int = DEFAULT_DIVISION
    tracks: list[list[Event]] = field(default_factory=list)
    format: int = FORMAT_TRACKS


def channel_message(tick: int, kind: int, channel: int, *data: int) -> Event:
    return Event(tick, bytes([kind | channel, *data]))


def meta_event(tick: int, meta_type: int, data: bytes) -> Event:
    return Event(tick, bytes([META, meta_type]) + variable_length(len(data)) + data)


def end_of_track(tick: int) -> Event:
    return meta_event(tick, META_END_OF_TRACK, b"")


def system_exclusive(tick: int, data: bytes) -> Event:
    """Append the 0xF7 terminator and encode a complete system-exclusive message."""
    body = data + bytes([END_OF_EXCLUSIVE])
    return Event(tick, bytes([SYSTEM_EXCLUSIVE]) + variable_length(len(body)) + body)


def variable_length(value: int) -> bytes:
    if not 0 <= value <= MAX_VARIABLE_LENGTH:
        raise ValueError(f"variable-length value must be 0-{MAX_VARIABLE_LENGTH}, got {value!r}")

    groups = [value & VALUE_MASK]
    value >>= VALUE_BITS
    while value:
        groups.append(value & VALUE_MASK | MORE_BYTES)
        value >>= VALUE_BITS

    return bytes(reversed(groups))


def read_variable_length(data: Buffer, offset: int) -> tuple[int, int]:
    """Decode a variable-length MIDI integer and report the first following byte offset."""
    data = view_of(data)
    data = data.cast("B") if data.c_contiguous else memoryview(data.tobytes())
    if offset < 0:
        raise ValueError(f"offset must be nonnegative, got {offset!r}")

    return _read_variable_length(data, offset, 0)


def _read_variable_length(data: bytes | memoryview, offset: int, base: int) -> tuple[int, int]:
    value = 0
    for _ in range(MAX_VARIABLE_LENGTH_SIZE):
        if offset >= len(data):
            raise FormatError(
                f"missing variable-length byte in {len(data)} bytes of data", offset=base + offset, code="truncated"
            )

        byte = data[offset]
        offset += 1
        value = value << VALUE_BITS | byte & VALUE_MASK
        if not byte & MORE_BYTES:
            return value, offset

    raise FormatError("variable-length integer exceeds 4 bytes", offset=base + offset, code="bad-value")


def read_midi(data: Buffer) -> MidiFile:
    """Read MIDI tracks including their stored end markers.

    Raises:
        FormatError: If a header or event is incomplete or malformed.
        UnsupportedError: If timing uses SMPTE or the file uses format 2.
    """
    data = view_of(data)
    data = data.cast("B") if data.c_contiguous else memoryview(data.tobytes())
    reader = BinaryReader(data, ByteOrder.BIG)
    if bytes(data[:CHUNK_ID_SIZE]) != b"MThd":
        raise FormatError(
            f"expected MIDI signature b'MThd', got {bytes(data[:CHUNK_ID_SIZE])!r}",
            offset=0,
            code="bad-magic",
            where="the file header",
        )

    header_size = reader.u32_at(CHUNK_ID_SIZE)
    if header_size < HEADER_SIZE:
        raise FormatError(
            f"midi header size must be at least {HEADER_SIZE}, got {header_size}",
            offset=CHUNK_ID_SIZE,
            code="bad-layout",
            where="the file header",
        )

    reader.view_at(CHUNK_HEADER_SIZE, header_size)

    file_format, track_count, division = reader.unpack_at(CHUNK_HEADER_SIZE, "3H")
    if file_format == 2:
        raise UnsupportedError("midi format 2 uses independent tracks and is unsupported", offset=CHUNK_HEADER_SIZE)

    if file_format not in (FORMAT_SINGLE_TRACK, FORMAT_TRACKS):
        raise FormatError(f"expected MIDI format 0 or 1, got {file_format}", offset=CHUNK_HEADER_SIZE, code="bad-value")

    if file_format == FORMAT_SINGLE_TRACK and track_count != 1:
        raise FormatError(
            f"midi format 0 requires one track, got {track_count}", offset=CHUNK_HEADER_SIZE + 2, code="bad-count"
        )

    if division > MAX_DIVISION:
        raise UnsupportedError(f"midi division {division:#06x} uses unsupported SMPTE timing")

    if division == 0:
        raise FormatError("midi division is 0 ticks per quarter note", code="bad-value")

    midi = MidiFile(division, [], file_format)
    offset = CHUNK_HEADER_SIZE + header_size
    while offset + CHUNK_HEADER_SIZE <= len(data) and len(midi.tracks) < track_count:
        chunk_id, size = reader.unpack_at(offset, "4sI")
        start = offset + CHUNK_HEADER_SIZE
        chunk = reader.view_at(start, size)
        if chunk_id == b"MTrk":
            midi.tracks.append(_read_track(bytes(chunk), start))

        offset = start + size

    if len(midi.tracks) != track_count:
        raise FormatError(
            f"midi header declares {track_count} tracks, found {len(midi.tracks)}", offset=offset, code="bad-count"
        )

    return midi


def _read_track(data: bytes, base: int) -> list[Event]:
    events = []
    tick = 0
    offset = 0
    running_status = None
    while offset < len(data):
        delta, offset = _read_variable_length(data, offset, base)
        tick += delta
        if offset >= len(data):
            raise FormatError("missing MIDI event after delta time", offset=base + offset, code="truncated")

        status = data[offset]
        if status & STATUS_BIT:
            offset += 1
        elif running_status is None:
            raise FormatError(
                f"midi data byte {status:#04x} has no running status", offset=base + offset, code="bad-value"
            )
        else:
            status = running_status

        start = offset
        if status in (META, SYSTEM_EXCLUSIVE, SYSTEM_EXCLUSIVE_CONTINUED):
            if status == META:
                offset += 1

            length, offset = _read_variable_length(data, offset, base)
            offset += length
            running_status = None
        elif status < SYSTEM_EXCLUSIVE:
            offset += 1 if status & MESSAGE_MASK in ONE_DATA_BYTE else 2
            running_status = status
        else:
            raise FormatError(
                f"system message {status:#04x} is not valid in a MIDI track", offset=base + start - 1, code="bad-value"
            )

        if offset > len(data):
            raise FormatError(
                f"midi event ends at {offset}, beyond track size {len(data)}", offset=base + start, code="truncated"
            )

        if status < SYSTEM_EXCLUSIVE:
            for index in range(start, offset):
                if data[index] & STATUS_BIT:
                    raise FormatError(
                        f"expected MIDI data byte below 128, got {data[index]}", offset=base + index, code="bad-value"
                    )

        event = Event(tick, bytes([status]) + data[start:offset])
        events.append(event)
        if event.meta_type == META_END_OF_TRACK:
            break

    return events


def write_midi(midi: MidiFile) -> bytes:
    """Write track events in tick order and terminate each track.

    A stored end marker preserves trailing silence when it follows the final event.
    """
    if not 0 < midi.division <= MAX_DIVISION:
        raise ValueError(f"midi division must be 1-{MAX_DIVISION}, got {midi.division!r}")

    if midi.format not in (FORMAT_SINGLE_TRACK, FORMAT_TRACKS):
        raise ValueError(f"expected MIDI format 0 or 1, got {midi.format!r}")

    if midi.format == FORMAT_SINGLE_TRACK and len(midi.tracks) != 1:
        raise ValueError(f"midi format 0 requires one track, got {len(midi.tracks)}")

    writer = BinaryWriter(ByteOrder.BIG)
    writer.write(b"MThd")
    writer.u32(HEADER_SIZE)
    writer.pack("3H", midi.format, len(midi.tracks), midi.division)

    for events in midi.tracks:
        writer.write(b"MTrk")
        size = writer.reserve("I")
        start = writer.pos
        tick = 0
        for event in sorted(events, key=lambda event: event.tick):
            if event.meta_type != META_END_OF_TRACK:
                writer.write(variable_length(event.tick - tick))
                writer.write(event.data)
                tick = event.tick

        end = max((event.tick for event in events), default=0)
        writer.write(variable_length(end - tick))
        writer.write(end_of_track(end).data)
        writer.fill(size, writer.pos - start)

    return writer.getvalue()
