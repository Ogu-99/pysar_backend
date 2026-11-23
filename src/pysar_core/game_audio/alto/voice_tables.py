"""Keep the voice tables of Super Mario Bros. Wonder in step with replaced voice lines.

Wonder keeps a table per language in Voice/BwavInfo/<language>.byml.zs, a BYML document keyed by name hash. Each entry
describes one voice recording in Voice/Resource/<language>: its header checksum and, per channel, its DSP-ADPCM
coefficients, initial decoder state, sample count and where its samples start. Every retail entry matches its
recording's header, in both editions and in the add-on content. Pysar can't compute the name hashes, so it finds an
entry by the checksum of the recording it describes.

patched() updates entries in place. Every field it changes has a fixed size, so the rest of the table keeps its bytes.
A value the game's writer shares between entries gets a copy of its own at the end of the document first.

A few add-on content lines are the same recording under two names, so they share a checksum. Replacing one of them
updates the entries of both.

    >>> table = patched(data, {old_checksum: bwav.read_metadata(stream)})
"""

import struct
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from pysar_core.binary import BinaryReader, Buffer, align_up
from pysar_core.errors import FormatError, UnsupportedError, WriteError
from pysar_core.formats import bwav, byml
from pysar_core.game_audio.alto.resources import Collection
from pysar_core.model.files import SoundFile
from pysar_core.platform import ByteOrder

TABLES = PurePosixPath("Voice/BwavInfo")
RESOURCES = PurePosixPath("Voice/Resource")
SUFFIX = ".byml.zs"
COEFFICIENTS_SIZE = 32
CONTEXT_SIZE = 6
_CONTEXT = struct.Struct("<Hhh")


@dataclass(frozen=True, slots=True)
class Channel:
    """One channel of a table entry, as the game reads it instead of the recording's header.

    Attributes:
        context: The predictor and scale, then the two history samples, of the first DSP-ADPCM frame.
        offset: Where the channel's samples start in the recording.
    """

    coefficients: tuple[int, ...]
    context: tuple[int, int, int]
    sample_count: int
    offset: int


@dataclass(slots=True)
class _ChannelSlots:
    """Where one channel's values are stored. Binaries are stored through an offset in their slot.

    Attributes:
        dictionary: The offset of the channel's dictionary, which holds the other slots.
    """

    dictionary: int
    coefficients: int
    context: int
    sample_count: int
    offset: int


@dataclass(slots=True)
class _Entry:
    checksum: int
    checksum_slot: int
    channels: list[_ChannelSlots] = field(default_factory=list)


def table_path(language: str) -> PurePosixPath:
    """Where a language's table is inside the romfs, like Voice/BwavInfo/USen.byml.zs."""
    return TABLES / f"{language}{SUFFIX}"


def language_of(path: PurePosixPath) -> str | None:
    """The language folder of a recording inside the romfs, like USen. None outside Voice/Resource."""
    parts = path.parts
    return parts[2] if len(parts) > 3 and parts[:2] == RESOURCES.parts else None


def table_of(collection: Collection, file: SoundFile) -> PurePosixPath | None:
    """Find the game's voice table for a stream file, by its path inside the romfs. None if no table describes it."""
    relative = collection.streams.get(file)
    language = None if relative is None else language_of(collection.inside / relative)
    if language is None:
        return None
    table = table_path(language)
    return table if collection.game_file(table) is not None else None


def entries(data: Buffer) -> dict[int, list[tuple[Channel, ...]]]:
    """Read every entry's channels, by the checksum of the recording each describes.

    Raises:
        FormatError: If data isn't a voice table.
    """
    table = _Table(data)
    found: dict[int, list[tuple[Channel, ...]]] = {}
    for entry in table.entries:
        found.setdefault(entry.checksum, []).append(tuple(table.channel(slots) for slots in entry.channels))
    return found


def patched(data: Buffer, changes: Mapping[int, bwav.Metadata]) -> bytes:
    """Return the table with the entries of each old checksum in changes describing the new recording.

    Checksums the table has no entry for are skipped.

    Raises:
        FormatError: If data isn't a voice table.
        UnsupportedError: If a value to change is shared with an entry of another recording.
        WriteError: If a new recording isn't DSP-ADPCM or has another channel count than its entry.
    """
    table = _Table(data)
    out = bytearray(data)
    for entry in table.entries:
        new = changes.get(entry.checksum)
        if new is None:
            continue
        if len(new.channels) != len(entry.channels):
            raise WriteError(
                f"channel count of voice recording 0x{entry.checksum:08X} must stay {len(entry.channels)} to match "
                f"its table, got {len(new.channels)}"
            )
        if any(channel.codec != bwav.FORMAT_ADPCM for channel in new.channels):
            raise WriteError(f"voice recording 0x{entry.checksum:08X} must stay DSP-ADPCM to match its table")
        table.check_owned(entry)
        struct.pack_into("<I", out, entry.checksum_slot, new.checksum)
        for slots, channel in zip(entry.channels, new.channels, strict=True):
            struct.pack_into("<I", out, slots.sample_count, channel.sample_count)
            struct.pack_into("<I", out, slots.offset, channel.offset)
            coefficients = struct.pack("<16h", *channel.coefficients)
            _store_binary(out, table, slots.coefficients, coefficients)
            context = _CONTEXT.pack(channel.predictor, channel.history1, channel.history2)
            _store_binary(out, table, slots.context, context)
    return bytes(out)


def _store_binary(out: bytearray, table: "_Table", slot: int, value: bytes) -> None:
    """Write a binary value through its slot. A value other slots use too gets a new copy at the end."""
    at = struct.unpack_from("<I", out, slot)[0]
    if out[at + 4 : at + 4 + len(value)] == value:
        return
    if table.users[at] > 1:
        table.users[at] -= 1
        out += bytes(-len(out) % 4)
        at = len(out)
        out += struct.pack("<I", len(value)) + bytes(len(value))
        table.users[at] = 1
        struct.pack_into("<I", out, slot, at)
    out[at + 4 : at + 4 + len(value)] = value


class _Table:
    """The slots of a voice table's values, found by walking its BYML nodes."""

    def __init__(self, data: Buffer) -> None:
        reader = BinaryReader(data, ByteOrder.LITTLE)
        if reader.bytes_at(0, 2) != b"YB" or reader.unpack_at(2, "H")[0] != byml.HASH_MAP_VERSION:
            raise FormatError("voice table isn't a little-endian BYML version 7 document", code="bad-magic")
        self.reader = reader
        self.keys = byml.key_table(data)
        # How many slots point at each binary value
        self.users: dict[int, int] = {}
        # The checksums of the entries using each channel dictionary. Changing a shared one would change them all.
        self.owners: dict[int, set[int]] = {}
        self.entries = [self._entry(at, slot) for at, slot in self._root()]

    def _root(self) -> list[tuple[int, int]]:
        """Return each entry's dictionary offset and the slot holding it."""
        reader = self.reader
        root = reader.u32_at(12)
        count = self._node(root, byml.HASH_MAP, "the root")
        reader.check(root + 4, count * 9)
        types = reader.bytes_at(root + 4 + count * 8, count)
        if any(kind != byml.DICTIONARY for kind in types):
            raise FormatError("voice table entries must be dictionaries", offset=root, code="bad-value")
        slots = [root + 8 + index * 8 for index in range(count)]
        return [(reader.u32_at(slot), slot) for slot in slots]

    def _entry(self, at: int, slot: int) -> _Entry:
        values = self._dictionary(at)
        checksum_slot, kind = self._required(values, "Hash", at)
        channels_slot, channels_kind = self._required(values, "ChannelInfo", at)
        if kind not in (byml.UINT, byml.INT) or channels_kind != byml.ARRAY:
            raise FormatError("voice table entry has the wrong value types", offset=at, code="bad-value")
        entry = _Entry(self.reader.u32_at(checksum_slot), checksum_slot)
        array = self.reader.u32_at(channels_slot)
        count = self._node(array, byml.ARRAY, "a channel list")
        values_at = align_up(array + 4 + count, 4)
        self.reader.check(values_at, count * 4)
        for index in range(count):
            channel = self.reader.u32_at(values_at + index * 4)
            if self.reader.bytes_at(array + 4 + index, 1)[0] != byml.DICTIONARY:
                raise FormatError("voice table channels must be dictionaries", offset=array, code="bad-value")
            entry.channels.append(self._channel(channel))
            self.owners.setdefault(channel, set()).add(entry.checksum)
        return entry

    def _channel(self, at: int) -> _ChannelSlots:
        values = self._dictionary(at)
        slots = [self._required(values, name, at) for name in ("AdpcmParameter", "AdpcmContext", "SampleNum")]
        offset = self._required(values, "WaveDataOffset", at)
        for (slot, kind), size in zip(slots[:2], (COEFFICIENTS_SIZE, CONTEXT_SIZE), strict=True):
            binary = self.reader.u32_at(slot)
            if kind != byml.BINARY or self.reader.u32_at(binary) != size:
                raise FormatError(f"voice table channel value must be {size} bytes", offset=binary, code="bad-value")
            self.reader.check(binary + 4, size)
            self.users[binary] = self.users.get(binary, 0) + 1
        if any(kind not in (byml.UINT, byml.INT) for _, kind in (slots[2], offset)):
            raise FormatError("voice table channel counts must be integers", offset=at, code="bad-value")
        return _ChannelSlots(at, slots[0][0], slots[1][0], slots[2][0], offset[0])

    def channel(self, slots: _ChannelSlots) -> Channel:
        reader = self.reader
        coefficients = struct.unpack("<16h", reader.bytes_at(reader.u32_at(slots.coefficients) + 4, COEFFICIENTS_SIZE))
        context = _CONTEXT.unpack(reader.bytes_at(reader.u32_at(slots.context) + 4, CONTEXT_SIZE))
        return Channel(coefficients, context, reader.u32_at(slots.sample_count), reader.u32_at(slots.offset))

    def check_owned(self, entry: _Entry) -> None:
        """Raise UnsupportedError if a channel of entry is also a channel of another recording's entry."""
        for slots in entry.channels:
            if self.owners[slots.dictionary] != {entry.checksum}:
                raise UnsupportedError(
                    f"voice table shares the channels of 0x{entry.checksum:08X} with another recording",
                    offset=slots.dictionary,
                )

    def _node(self, at: int, kind: int, what: str) -> int:
        self.reader.check(at, 4)
        if self.reader.bytes_at(at, 1)[0] != kind:
            raise FormatError(f"voice table has the wrong node type for {what}", offset=at, code="bad-value")
        return int.from_bytes(self.reader.bytes_at(at + 1, 3), "little")

    def _dictionary(self, at: int) -> dict[str, tuple[int, int]]:
        """Return each key's value slot and value type."""
        count = self._node(at, byml.DICTIONARY, "an entry")
        self.reader.check(at + 4, count * 8)
        values = {}
        for index in range(count):
            entry = at + 4 + index * 8
            key = int.from_bytes(self.reader.bytes_at(entry, 3), "little")
            if key >= len(self.keys):
                raise FormatError(f"voice table key {key} is outside its key table", offset=entry, code="bad-reference")
            values[self.keys[key]] = entry + 4, self.reader.bytes_at(entry + 3, 1)[0]
        return values

    def _required(self, values: dict[str, tuple[int, int]], name: str, at: int) -> tuple[int, int]:
        found = values.get(name)
        if found is None:
            raise FormatError(f"voice table entry has no {name!r}", offset=at, code="missing-section")
        return found
